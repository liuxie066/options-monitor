"""Phase 1b-1 production host UDS auth proxy with Option A tool stripping and DeepSeek shim.

Security invariants:
- Listens exclusively on a per-run Unix Domain Socket with SO_PEERCRED UID/GID (and optional cgroup) verification.
- Terminates single-run one-time dummy client tokens (constant-time compare); injects real upstream credentials
  strictly via a host-side callback right before the upstream call. Real secrets never enter the sandbox, logs,
  error responses, or audit records.
- Option A / dayu-research policy: accepts Codex 0.128.0 built-in tool fields at the local boundary, unconditionally
  strips them, and forces ``tools=[]`` and ``tool_choice="none"`` on every forwarded upstream request.
- Supports OpenAI native ``POST /v1/responses`` passthrough and DeepSeek ``POST /v1/chat/completions`` local shim
  (request translation, strict ``tool_calls`` rejection, host-side ``om.analysis.result.v1`` schema + egress validation,
  and re-framing into Responses SSE or JSON).
- Zero SSRF / redirect bypass / ReDoS: upstream scheme/host/port/path come strictly from validated server-side
  allowlists; DNS resolutions are checked against private/loopback/link-local ranges before TLS connect; 3xx
  redirects are never followed and always rejected; zero retries.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
import ssl
import threading
import time
from typing import Any, Literal

from src.application.analysis.contracts import (
    AnalysisExportError,
    canonical_json_bytes,
    load_strict_json_bytes,
)
from src.application.analysis.egress_guard import validate_egress_payload
from src.application.analysis.production_baseline import (
    PRODUCTION_RUNTIME_MAX_SEC,
    PRODUCTION_SANDBOX_GID,
    PRODUCTION_SANDBOX_UID,
    ProductionAnalysisError,
)
from src.application.analysis.trial_1b0.fake_proxy import (
    ALLOWED_CLIENT_HEADERS as _BASE_ALLOWED_CLIENT_HEADERS,
    ALLOWED_RESPONSES_TOP_KEYS,
    ALLOWED_SSE_EVENT_TYPES,
    FORBIDDEN_OUTPUT_ITEM_TYPES,
    PeerIdentity,
    read_linux_uds_peer_identity,
)
from src.application.analysis.trial_1b0.sandbox_spec import (
    SAFE_MODEL_ID_RE,
    Trial1b0Error,
    parse_and_validate_result_v1_bytes,
    validate_trial_run_id,
)


ProviderProtocol = Literal["openai_responses", "deepseek_chat_completions"]

ALLOWED_PROVIDER_PROTOCOLS = frozenset({"openai_responses", "deepseek_chat_completions"})
DEFAULT_ALLOWED_UPSTREAM_HOSTS = frozenset({"api.deepseek.com", "api.openai.com"})
ALLOWED_PROTOCOL_PATHS: dict[str, frozenset[str]] = {
    "openai_responses": frozenset({"/v1/responses"}),
    "deepseek_chat_completions": frozenset({"/v1/chat/completions", "/chat/completions"}),
}

# Real Codex 0.128.0 client metadata headers accepted at the local UDS boundary
# and strictly stripped (never forwarded upstream).
CODEX_STRIPPED_CLIENT_HEADERS = frozenset(
    {
        "originator",
        "session_id",
        "x-client-request-id",
        "x-codex-beta-features",
        "x-codex-turn-metadata",
        "x-codex-window-id",
    }
)

ALLOWED_CLIENT_HEADERS = _BASE_ALLOWED_CLIENT_HEADERS | CODEX_STRIPPED_CLIENT_HEADERS

# Option A exempted incoming client keys that are ALWAYS stripped / overwritten before upstream forwarding.
OPTION_A_STRIPPED_CLIENT_KEYS = frozenset({"tools", "tool_choice", "parallel_tool_calls"})

# Real Codex 0.128.0 top-level metadata keys accepted at the local UDS boundary and strictly stripped
# (never forwarded upstream).
CODEX_STRIPPED_RESPONSES_KEYS = frozenset({"client_metadata", "include", "prompt_cache_key"})

# Controlled minimal financial analysis system prompt replacing Codex 0.128.0's built-in 14.7 KB coding
# instructions (which contain literal 'https://.' triggering egress_guard false positives and wasting tokens).
CONTROLLED_ANALYSIS_SYSTEM_INSTRUCTIONS = (
    "You are a read-only financial options analysis assistant. "
    "Analyze only the supplied structured input facts and never invent external data. "
    "Return strictly valid JSON conforming to the om.analysis.result.v1 schema with no markdown wrapper. "
    "Do not call any tools, functions, commands, or external actions."
)

# Non-exempted keys strictly forbidden in incoming client requests.
FORBIDDEN_CLIENT_RESPONSES_KEYS = frozenset(
    {
        "functions",
        "function_call",
        "previous_response_id",
        "conversation",
        "attachments",
        "file_ids",
        "metadata",
        "user",
        "mcp_servers",
        "background",
    }
)

ALLOWED_INCOMING_RESPONSES_KEYS = (
    ALLOWED_RESPONSES_TOP_KEYS | OPTION_A_STRIPPED_CLIENT_KEYS | CODEX_STRIPPED_RESPONSES_KEYS
)
ALLOWED_SHIM_INPUT_ROLES = frozenset({"system", "developer", "user", "assistant"})
ALLOWED_SHIM_CONTENT_PART_TYPES = frozenset({"input_text", "output_text", "text"})


def validate_extra_client_headers(headers: Iterable[str]) -> frozenset[str]:
    """Validate optional extra client header allowlist entries (all stripped before upstream forwarding)."""
    if isinstance(headers, (str, bytes)):
        raise ProductionAnalysisError(
            "PROXY_INVALID_EXTRA_HEADERS",
            "extra_allowed_client_headers must be a collection of header names, not a string",
        )
    normalized: set[str] = set()
    for raw in headers:
        if not isinstance(raw, str):
            raise ProductionAnalysisError("PROXY_INVALID_EXTRA_HEADERS", "Header name must be a string")
        hdr = raw.strip().lower()
        if (
            not (1 <= len(hdr) <= 128)
            or hdr == "transfer-encoding"
            or not all(("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in "-_" for ch in hdr)
        ):
            raise ProductionAnalysisError(
                "PROXY_INVALID_EXTRA_HEADERS",
                f"Invalid extra allowed client header name: {raw!r}",
            )
        normalized.add(hdr)
    return frozenset(normalized)


def generate_one_time_dummy_token() -> str:
    """Generate a single-run one-time dummy bearer token for sandbox -> local UDS proxy auth."""
    return f"dummy-{secrets.token_hex(16)}"


def _is_safe_ascii_hostname(host: str) -> bool:
    if not isinstance(host, str) or not (1 <= len(host) <= 253):
        return False
    if host != host.lower() or host.endswith(".") or host.startswith("."):
        return False
    labels = host.split(".")
    for label in labels:
        if not (1 <= len(label) <= 63):
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
        if not all(("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "-" for ch in label):
            return False
    return True


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _is_public_global_ip(addr: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return bool(
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


@dataclass(frozen=True)
class UpstreamEndpointConfig:
    """Server-side allowlisted upstream endpoint configuration (never derived from client requests)."""

    provider_protocol: ProviderProtocol
    host: str
    path: str
    port: int = 443
    scheme: str = "https"
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_UPSTREAM_HOSTS
    timeout_sec: float = 60.0
    allow_insecure_loopback_http: bool = False

    def validate(self) -> None:
        if self.provider_protocol not in ALLOWED_PROVIDER_PROTOCOLS:
            raise ProductionAnalysisError(
                "PROXY_INVALID_PROVIDER_PROTOCOL",
                f"Unsupported provider_protocol: {self.provider_protocol!r}",
            )
        if not isinstance(self.host, str) or not self.host:
            raise ProductionAnalysisError("PROXY_INVALID_UPSTREAM_HOST", "Upstream host must be a non-empty string")
        if self.host != self.host.lower() or any(ch.isspace() or ch in "@/?#:" for ch in self.host):
            raise ProductionAnalysisError("PROXY_INVALID_UPSTREAM_HOST", "Upstream host contains forbidden characters")
        if not self.allowed_hosts or self.host not in self.allowed_hosts:
            raise ProductionAnalysisError(
                "PROXY_UPSTREAM_HOST_NOT_ALLOWED",
                f"Upstream host {self.host!r} is not in the configured domain allowlist",
            )
        if not isinstance(self.port, int) or isinstance(self.port, bool) or not (1 <= self.port <= 65535):
            raise ProductionAnalysisError("PROXY_INVALID_UPSTREAM_PORT", "Upstream port must be in 1..65535")
        allowed_paths = ALLOWED_PROTOCOL_PATHS[self.provider_protocol]
        if self.path not in allowed_paths:
            raise ProductionAnalysisError(
                "PROXY_INVALID_UPSTREAM_PATH",
                f"Upstream path {self.path!r} is not permitted for {self.provider_protocol}",
            )
        if (
            isinstance(self.timeout_sec, bool)
            or not isinstance(self.timeout_sec, (int, float))
            or not (0.1 <= float(self.timeout_sec) <= float(PRODUCTION_RUNTIME_MAX_SEC))
        ):
            raise ProductionAnalysisError(
                "PROXY_INVALID_TIMEOUT",
                f"Upstream timeout must be within 0.1..{PRODUCTION_RUNTIME_MAX_SEC}s",
            )
        if self.scheme == "https":
            if _is_ip_literal(self.host) or not _is_safe_ascii_hostname(self.host) or self.host == "localhost":
                raise ProductionAnalysisError(
                    "PROXY_UPSTREAM_HOST_NOT_ALLOWED",
                    "Production HTTPS upstream host must be an allowlisted DNS domain name",
                )
        elif self.scheme == "http":
            if not self.allow_insecure_loopback_http or self.host not in {"127.0.0.1", "localhost"}:
                raise ProductionAnalysisError(
                    "PROXY_UPSTREAM_HTTPS_REQUIRED",
                    "Only HTTPS is permitted for production upstreams",
                )
        else:
            raise ProductionAnalysisError("PROXY_UPSTREAM_HTTPS_REQUIRED", f"Unsupported scheme: {self.scheme!r}")


class _PinnedPublicHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that resolves DNS, blocks private/loopback/link-local IPs, and enforces TLS>=1.2 SNI."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        dns_resolver: Callable[[str, int], list[str]] | None = None,
    ) -> None:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        super().__init__(host, port=port, timeout=timeout, context=ctx)
        self._dns_resolver = dns_resolver

    def _resolve_public_ips(self) -> list[str]:
        if self._dns_resolver is not None:
            ips = list(self._dns_resolver(self.host, self.port))
        else:
            infos = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
            ips = list(dict.fromkeys(str(info[4][0]) for info in infos))
        if not ips:
            raise ProductionAnalysisError("PROXY_UPSTREAM_DNS_EMPTY", "Upstream hostname resolved to no addresses")
        for addr in ips:
            if not _is_public_global_ip(addr):
                raise ProductionAnalysisError(
                    "PROXY_UPSTREAM_PRIVATE_IP_FORBIDDEN",
                    "Upstream DNS resolution returned a non-public IP address",
                )
        return ips

    def connect(self) -> None:
        ips = self._resolve_public_ips()
        last_exc: OSError | None = None
        raw_sock: socket.socket | None = None
        for addr in ips:
            try:
                raw_sock = socket.create_connection((addr, self.port), self.timeout, self.source_address)
                break
            except OSError as exc:
                last_exc = exc
        if raw_sock is None:
            raise last_exc or OSError("Failed to connect to resolved upstream address")
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            raw_sock.close()
            raise


@dataclass
class ProductionProxyRunAuth:
    """Single-run authorization & policy state for the Phase 1b-1 host UDS proxy."""

    run_id: str
    allowed_models: frozenset[str]
    dummy_client_token: str = field(default_factory=generate_one_time_dummy_token)
    epoch: int = 1
    worker_uid: int = PRODUCTION_SANDBOX_UID
    worker_gid: int = PRODUCTION_SANDBOX_GID
    expected_cgroup_suffix: str | None = None
    upstream_model_override: str | None = None
    max_requests: int = 1
    max_request_bytes: int = 131072
    max_response_bytes: int = 262144
    max_sse_frames: int = 512
    max_sse_frame_bytes: int = 16384
    expected_host_values: frozenset[str] = frozenset({"127.0.0.1", "localhost"})
    expected_kind: str | None = None
    expected_scope: Mapping[str, Any] | None = None
    expected_snapshot_sha256: str | None = None
    real_account_labels: tuple[str, ...] = ()
    enforce_result_v1_schema: bool = True
    deadline_monotonic: float = field(default_factory=lambda: time.monotonic() + float(PRODUCTION_RUNTIME_MAX_SEC))
    revoked: bool = False
    request_count: int = 0
    upstream_forwarded_count: int = 0

    def __post_init__(self) -> None:
        try:
            validate_trial_run_id(self.run_id)
        except Trial1b0Error as exc:
            raise ProductionAnalysisError(exc.code, exc.message) from exc
        if not isinstance(self.epoch, int) or isinstance(self.epoch, bool) or self.epoch < 1:
            raise ProductionAnalysisError("INVALID_EPOCH", "epoch must be a positive integer")
        if not isinstance(self.worker_uid, int) or isinstance(self.worker_uid, bool) or self.worker_uid < 0:
            raise ProductionAnalysisError("INVALID_WORKER_UID", "worker_uid must be a non-negative integer")
        if not isinstance(self.worker_gid, int) or isinstance(self.worker_gid, bool) or self.worker_gid < 0:
            raise ProductionAnalysisError("INVALID_WORKER_GID", "worker_gid must be a non-negative integer")
        if not self.allowed_models:
            raise ProductionAnalysisError("INVALID_MODEL_ALLOWLIST", "allowed_models must be non-empty")
        for model_id in self.allowed_models:
            if not isinstance(model_id, str) or not SAFE_MODEL_ID_RE.fullmatch(model_id) or "latest" in model_id.lower():
                raise ProductionAnalysisError("INVALID_MODEL_ALLOWLIST", f"Unsafe model id in allowlist: {model_id!r}")
        if self.upstream_model_override is not None:
            if (
                not isinstance(self.upstream_model_override, str)
                or not SAFE_MODEL_ID_RE.fullmatch(self.upstream_model_override)
                or "latest" in self.upstream_model_override.lower()
            ):
                raise ProductionAnalysisError("INVALID_MODEL_ID", "upstream_model_override must be fixed and safe")
        if (
            not isinstance(self.dummy_client_token, str)
            or len(self.dummy_client_token) < 5
            or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in self.dummy_client_token)
        ):
            raise ProductionAnalysisError("INVALID_DUMMY_TOKEN", "dummy_client_token must be a clean non-empty token")
        if not isinstance(self.max_requests, int) or isinstance(self.max_requests, bool) or self.max_requests < 1:
            raise ProductionAnalysisError("INVALID_MAX_REQUESTS", "max_requests must be >= 1")
        if (
            not isinstance(self.max_request_bytes, int)
            or isinstance(self.max_request_bytes, bool)
            or self.max_request_bytes < 256
        ):
            raise ProductionAnalysisError("INVALID_MAX_REQUEST_BYTES", "max_request_bytes must be >= 256")
        if (
            not isinstance(self.max_response_bytes, int)
            or isinstance(self.max_response_bytes, bool)
            or self.max_response_bytes < 256
        ):
            raise ProductionAnalysisError("INVALID_MAX_RESPONSE_BYTES", "max_response_bytes must be >= 256")
        if not isinstance(self.max_sse_frames, int) or isinstance(self.max_sse_frames, bool) or self.max_sse_frames < 1:
            raise ProductionAnalysisError("INVALID_MAX_SSE_FRAMES", "max_sse_frames must be >= 1")
        if (
            not isinstance(self.max_sse_frame_bytes, int)
            or isinstance(self.max_sse_frame_bytes, bool)
            or self.max_sse_frame_bytes < 256
        ):
            raise ProductionAnalysisError("INVALID_MAX_SSE_FRAME_BYTES", "max_sse_frame_bytes must be >= 256")


@dataclass(frozen=True)
class ProductionProxyAuditEvent:
    """Structured proxy audit event (guaranteed credential-free)."""

    outcome: str
    reason_code: str
    http_status: int
    provider_protocol: str
    method: str
    path: str
    request_bytes: int
    response_bytes: int
    sse_frames: int
    stripped_tool_count: int
    forwarded_to_upstream: bool
    peer_verified_by_linux_kernel: bool
    result_sha256: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    instructions_replaced: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "http_status": self.http_status,
            "provider_protocol": self.provider_protocol,
            "method": self.method,
            "path": self.path,
            "request_bytes": self.request_bytes,
            "response_bytes": self.response_bytes,
            "sse_frames": self.sse_frames,
            "stripped_tool_count": self.stripped_tool_count,
            "forwarded_to_upstream": self.forwarded_to_upstream,
            "peer_verified_by_linux_kernel": self.peer_verified_by_linux_kernel,
            "instructions_replaced": self.instructions_replaced,
            "result_sha256": self.result_sha256,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }


def _validate_responses_input_items(inp: Any) -> Any:
    """Validate incoming Responses API 'input' rejecting tool/function calls and unsupported parts."""
    if isinstance(inp, str):
        if not inp.strip():
            raise ProductionAnalysisError("PROXY_INPUT_REQUIRED", "Request input string must be non-empty")
        return inp
    if not isinstance(inp, list) or not inp:
        raise ProductionAnalysisError("PROXY_INVALID_INPUT", "Request 'input' must be a non-empty string or message list")
    cleaned: list[dict[str, Any]] = []
    for item in inp:
        if not isinstance(item, dict):
            raise ProductionAnalysisError("PROXY_INVALID_INPUT", "Input list items must be JSON objects")
        item_type = item.get("type")
        if item_type is not None and item_type != "message":
            raise ProductionAnalysisError(
                "PROXY_INPUT_TOOL_ITEM_FORBIDDEN",
                f"Disallowed input item type: {item_type!r}",
            )
        if any(k in item for k in ("tool_calls", "function_call", "call_id", "arguments")):
            raise ProductionAnalysisError("PROXY_INPUT_TOOL_ITEM_FORBIDDEN", "Tool call fields are forbidden in input")
        role = item.get("role")
        if not isinstance(role, str) or role not in ALLOWED_SHIM_INPUT_ROLES:
            raise ProductionAnalysisError("PROXY_INVALID_INPUT_ROLE", f"Disallowed input message role: {role!r}")
        content = item.get("content")
        if isinstance(content, str):
            clean_content: Any = content
        elif isinstance(content, list) and content:
            clean_parts: list[dict[str, str]] = []
            for part in content:
                if not isinstance(part, dict):
                    raise ProductionAnalysisError("PROXY_INVALID_INPUT", "Content parts must be objects")
                ptype = part.get("type")
                ptext = part.get("text")
                if ptype not in ALLOWED_SHIM_CONTENT_PART_TYPES or not isinstance(ptext, str):
                    raise ProductionAnalysisError(
                        "PROXY_UNSUPPORTED_CONTENT_PART",
                        f"Only text content parts are allowed, got {ptype!r}",
                    )
                clean_parts.append({"type": ptype, "text": ptext})
            clean_content = clean_parts
        else:
            raise ProductionAnalysisError("PROXY_INVALID_INPUT", "Message content must be a string or text part list")
        entry: dict[str, Any] = {"role": role, "content": clean_content}
        if item_type == "message":
            entry["type"] = "message"
        cleaned.append(entry)
    return cleaned


def sanitize_responses_request_option_a(
    payload: Any,
    *,
    run_auth: ProductionProxyRunAuth,
) -> tuple[dict[str, Any], bool, int]:
    """Validate incoming /v1/responses request and enforce Option A tool stripping.

    Returns ``(sanitized_outbound_responses_payload, client_wants_stream, stripped_tool_count)``.
    """
    if not isinstance(payload, dict):
        raise ProductionAnalysisError("PROXY_INVALID_PAYLOAD", "Request body must be a JSON object")

    for forbidden_key in FORBIDDEN_CLIENT_RESPONSES_KEYS:
        if forbidden_key in payload:
            raise ProductionAnalysisError("PROXY_FORBIDDEN_FIELD", f"Forbidden field in model request: {forbidden_key}")

    extra_keys = sorted(set(payload.keys()) - ALLOWED_INCOMING_RESPONSES_KEYS)
    if extra_keys:
        raise ProductionAnalysisError("PROXY_UNKNOWN_FIELDS", f"Unknown top-level fields: {extra_keys}")

    stripped_tool_count = 0
    if "tools" in payload:
        raw_tools = payload["tools"]
        if raw_tools is None:
            stripped_tool_count = 0
        elif isinstance(raw_tools, list):
            stripped_tool_count = len(raw_tools)
        else:
            raise ProductionAnalysisError("PROXY_INVALID_TOOLS_FIELD", "'tools' must be a list when present")

    model = payload.get("model")
    if not isinstance(model, str) or model not in run_auth.allowed_models:
        raise ProductionAnalysisError("PROXY_MODEL_NOT_ALLOWED", "Requested model is not in the configured allowlist")
    outbound_model = run_auth.upstream_model_override or model

    if payload.get("store", False) is not False:
        raise ProductionAnalysisError("PROXY_STORE_FORBIDDEN", "Session storage (store=true) is forbidden")

    stream = payload.get("stream", False)
    if not isinstance(stream, bool):
        raise ProductionAnalysisError("PROXY_INVALID_STREAM", "Expected boolean 'stream' field")

    if "input" not in payload:
        raise ProductionAnalysisError("PROXY_INPUT_REQUIRED", "Request must include 'input'")
    clean_input = _validate_responses_input_items(payload["input"])

    sanitized: dict[str, Any] = {
        "model": outbound_model,
        "input": clean_input,
        "stream": stream,
        "store": False,
        "tools": [],
        "tool_choice": "none",
    }

    if "instructions" in payload and payload["instructions"] is not None:
        if not isinstance(payload["instructions"], str):
            raise ProductionAnalysisError("PROXY_INVALID_INSTRUCTIONS", "'instructions' must be a string")
    # Unconditionally replace incoming instructions (e.g. Codex 0.128.0 built-in 14.7 KB coding prompt)
    # with the controlled minimal financial analysis prompt; CODEX_STRIPPED_RESPONSES_KEYS are never copied.
    sanitized["instructions"] = CONTROLLED_ANALYSIS_SYSTEM_INSTRUCTIONS

    if "max_output_tokens" in payload and payload["max_output_tokens"] is not None:
        max_tok = payload["max_output_tokens"]
        if not isinstance(max_tok, int) or isinstance(max_tok, bool) or not (1 <= max_tok <= 65536):
            raise ProductionAnalysisError("PROXY_INVALID_MAX_TOKENS", "'max_output_tokens' must be in 1..65536")
        sanitized["max_output_tokens"] = max_tok

    if "text" in payload and payload["text"] is not None:
        if not isinstance(payload["text"], dict):
            raise ProductionAnalysisError("PROXY_INVALID_TEXT_CONFIG", "'text' must be a JSON object")
        sanitized["text"] = payload["text"]

    if "reasoning" in payload and payload["reasoning"] is not None:
        if not isinstance(payload["reasoning"], dict):
            raise ProductionAnalysisError("PROXY_INVALID_REASONING_CONFIG", "'reasoning' must be a JSON object")
        sanitized["reasoning"] = payload["reasoning"]

    # Validate actual outbound payload (after stripping built-in client tools) through Stage 1a egress guard.
    try:
        validate_egress_payload(
            sanitized,
            context="question",
            forbidden_literals=run_auth.real_account_labels,
            max_text_length=max(4096, run_auth.max_request_bytes),
            allow_newlines=True,
        )
    except AnalysisExportError as exc:
        raise ProductionAnalysisError(
            f"PROXY_EGRESS_BLOCKED:{exc.code}",
            f"Egress safety blocked outbound request ({exc.code})",
        ) from exc

    return sanitized, stream, stripped_tool_count


def translate_responses_to_deepseek_chat(sanitized_responses: Mapping[str, Any]) -> dict[str, Any]:
    """Translate a sanitized /v1/responses payload into DeepSeek /v1/chat/completions format."""
    messages: list[dict[str, str]] = []
    instructions = sanitized_responses.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})

    inp = sanitized_responses.get("input")
    if isinstance(inp, str):
        messages.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item in inp:
            if not isinstance(item, dict):
                raise ProductionAnalysisError("PROXY_SHIM_INVALID_INPUT", "Expected dict message item")
            raw_role = item.get("role")
            if raw_role not in ALLOWED_SHIM_INPUT_ROLES:
                raise ProductionAnalysisError("PROXY_SHIM_INVALID_INPUT", f"Unsupported role: {raw_role!r}")
            mapped_role = "system" if raw_role == "developer" else str(raw_role)
            content = item.get("content")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                parts: list[str] = []
                for part in content:
                    if not isinstance(part, dict) or part.get("type") not in ALLOWED_SHIM_CONTENT_PART_TYPES:
                        raise ProductionAnalysisError("PROXY_SHIM_INVALID_INPUT", "Unsupported content part")
                    ptext = part.get("text")
                    if not isinstance(ptext, str):
                        raise ProductionAnalysisError("PROXY_SHIM_INVALID_INPUT", "Missing text in content part")
                    parts.append(ptext)
                text = "\n".join(parts)
            else:
                raise ProductionAnalysisError("PROXY_SHIM_INVALID_INPUT", "Unsupported content type")
            messages.append({"role": mapped_role, "content": text})
    else:
        raise ProductionAnalysisError("PROXY_SHIM_INVALID_INPUT", "Missing or invalid input")

    if not messages:
        raise ProductionAnalysisError("PROXY_SHIM_EMPTY_MESSAGES", "Translated chat messages list is empty")

    chat_payload: dict[str, Any] = {
        "model": sanitized_responses["model"],
        "messages": messages,
        "stream": False,
        "tools": [],
        "tool_choice": "none",
    }
    if "max_output_tokens" in sanitized_responses:
        chat_payload["max_tokens"] = sanitized_responses["max_output_tokens"]

    text_cfg = sanitized_responses.get("text")
    if isinstance(text_cfg, Mapping):
        fmt = text_cfg.get("format")
        if isinstance(fmt, Mapping) and fmt.get("type") in {"json_schema", "json_object"}:
            chat_payload["response_format"] = {"type": "json_object"}

    return chat_payload


def _normalize_usage(raw_usage: Any) -> dict[str, int] | None:
    if not isinstance(raw_usage, Mapping):
        return None
    in_tok = raw_usage.get("input_tokens", raw_usage.get("prompt_tokens"))
    out_tok = raw_usage.get("output_tokens", raw_usage.get("completion_tokens"))
    tot_tok = raw_usage.get("total_tokens")
    result: dict[str, int] = {}
    for key, val in (("input_tokens", in_tok), ("output_tokens", out_tok), ("total_tokens", tot_tok)):
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            result[key] = val
    return result or None


def _validate_model_output_text(text: str, *, run_auth: ProductionProxyRunAuth) -> str:
    """Validate final model output text via egress_guard and optional om.analysis.result.v1 schema."""
    if not isinstance(text, str) or not text:
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Model output text must be non-empty")
    try:
        validate_egress_payload(
            {"response": text},
            context="response",
            forbidden_literals=run_auth.real_account_labels,
            max_text_length=65536,
            allow_newlines=True,
        )
    except AnalysisExportError as exc:
        raise ProductionAnalysisError(
            f"PROXY_RESPONSE_EGRESS_BLOCKED:{exc.code}",
            "Model response blocked by egress safety filter",
        ) from exc

    if run_auth.enforce_result_v1_schema:
        try:
            parse_and_validate_result_v1_bytes(
                text.encode("utf-8"),
                max_bytes=65536,
                expected_run_id=run_auth.run_id,
                expected_kind=run_auth.expected_kind,
                expected_scope=run_auth.expected_scope,
                expected_snapshot_sha256=run_auth.expected_snapshot_sha256,
                real_account_labels=run_auth.real_account_labels,
            )
        except Trial1b0Error as exc:
            raise ProductionAnalysisError(
                f"PROXY_RESULT_SCHEMA_INVALID:{exc.code}",
                f"Upstream model output failed om.analysis.result.v1 schema validation ({exc.code})",
            ) from exc

    return text


def validate_deepseek_chat_response_bytes(
    raw_bytes: bytes,
    *,
    run_auth: ProductionProxyRunAuth,
) -> tuple[str, str, dict[str, int] | None, str]:
    """Validate DeepSeek /v1/chat/completions JSON, reject tool_calls, and return (text, sha256, usage, resp_id)."""
    try:
        parsed = load_strict_json_bytes(raw_bytes, label="deepseek_chat_response.json")
    except Exception as exc:
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_JSON", f"Upstream returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Upstream chat response must be an object")

    choices = parsed.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Expected exactly one choice in chat response")
    choice = choices[0]

    finish_reason = choice.get("finish_reason")
    if finish_reason in {"tool_calls", "function_call"}:
        raise ProductionAnalysisError("PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN", "Upstream emitted forbidden tool_calls")
    if finish_reason != "stop":
        raise ProductionAnalysisError(
            "PROXY_UPSTREAM_NOT_COMPLETED",
            f"Unexpected chat finish_reason: {finish_reason!r}",
        )

    message = choice.get("message")
    if not isinstance(message, dict):
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Choice missing message object")
    if message.get("tool_calls") or message.get("function_call") is not None:
        raise ProductionAnalysisError("PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN", "Upstream message contains forbidden tool_calls")
    if message.get("role") != "assistant":
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Choice message role must be 'assistant'")

    content = message.get("content")
    if not isinstance(content, str) or not content:
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Assistant message content is empty")

    validated_text = _validate_model_output_text(content, run_auth=run_auth)
    result_sha = hashlib.sha256(validated_text.encode("utf-8")).hexdigest()
    usage = _normalize_usage(parsed.get("usage"))
    raw_id = parsed.get("id")
    resp_id = raw_id if isinstance(raw_id, str) and 1 <= len(raw_id) <= 128 else f"resp_shim_{run_auth.run_id[:12]}"
    return validated_text, result_sha, usage, resp_id


def build_responses_json_from_text(
    text: str,
    *,
    response_id: str,
    usage: Mapping[str, int] | None = None,
) -> bytes:
    """Wrap validated assistant text into an OpenAI /v1/responses JSON envelope."""
    envelope: dict[str, Any] = {
        "id": response_id,
        "object": "response",
        "status": "completed",
        "output": [
            {
                "id": f"msg_{response_id}",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
    }
    if usage:
        envelope["usage"] = dict(usage)
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build_responses_sse_from_text(
    text: str,
    *,
    response_id: str,
    usage: Mapping[str, int] | None = None,
    chunk_size: int = 1024,
) -> tuple[bytes, int]:
    """Wrap validated assistant text into a canonical OpenAI /v1/responses SSE stream."""
    msg_id = f"msg_{response_id}"
    completed_resp: dict[str, Any] = {
        "id": response_id,
        "object": "response",
        "status": "completed",
        "output": [
            {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
    }
    if usage:
        completed_resp["usage"] = dict(usage)

    events: list[tuple[str, dict[str, Any]]] = [
        ("response.created", {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}}),
        (
            "response.in_progress",
            {"type": "response.in_progress", "response": {"id": response_id, "status": "in_progress"}},
        ),
        (
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"id": msg_id, "type": "message", "role": "assistant", "status": "in_progress", "content": []},
            },
        ),
        (
            "response.content_part.added",
            {
                "type": "response.content_part.added",
                "item_id": msg_id,
                "output_index": 0,
                "content_index": 0,
                "part": {"type": "output_text", "text": ""},
            },
        ),
    ]
    step = max(1, int(chunk_size))
    for offset in range(0, len(text), step):
        events.append(
            (
                "response.output_text.delta",
                {
                    "type": "response.output_text.delta",
                    "item_id": msg_id,
                    "output_index": 0,
                    "content_index": 0,
                    "delta": text[offset : offset + step],
                },
            )
        )
    events.extend(
        [
            (
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "item_id": msg_id,
                    "output_index": 0,
                    "content_index": 0,
                    "text": text,
                },
            ),
            (
                "response.content_part.done",
                {
                    "type": "response.content_part.done",
                    "item_id": msg_id,
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": text},
                },
            ),
            (
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": text}],
                    },
                },
            ),
            ("response.completed", {"type": "response.completed", "response": completed_resp}),
        ]
    )
    parts: list[str] = []
    for ev_name, ev_data in events:
        parts.append(f"event: {ev_name}\n")
        parts.append(f"data: {json.dumps(ev_data, ensure_ascii=False, separators=(',', ':'))}\n\n")
    return "".join(parts).encode("utf-8"), len(events)


def _extract_responses_output_text(resp_obj: Mapping[str, Any], *, run_auth: ProductionProxyRunAuth) -> str:
    output = resp_obj.get("output")
    if not isinstance(output, list) or len(output) != 1 or not isinstance(output[0], dict):
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Expected exactly one output item")
    item = output[0]
    item_type = item.get("type")
    if item_type in FORBIDDEN_OUTPUT_ITEM_TYPES or item_type != "message":
        raise ProductionAnalysisError("PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN", f"Disallowed output item type: {item_type!r}")
    if item.get("tool_calls") or item.get("function_call") is not None:
        raise ProductionAnalysisError("PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN", "Upstream output contains tool_calls")
    if item.get("role") != "assistant" or item.get("status") != "completed":
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Expected completed assistant message")
    content = item.get("content")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Expected single output_text part")
    part = content[0]
    if part.get("type") != "output_text" or not isinstance(part.get("text"), str) or not part["text"]:
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Expected non-empty output_text")
    return _validate_model_output_text(part["text"], run_auth=run_auth)


def _validate_openai_responses_json(
    raw_bytes: bytes,
    *,
    run_auth: ProductionProxyRunAuth,
) -> tuple[str, dict[str, int] | None]:
    try:
        parsed = load_strict_json_bytes(raw_bytes, label="openai_responses.json")
    except Exception as exc:
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_JSON", f"Upstream returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Upstream response must be a JSON object")
    if parsed.get("status") != "completed":
        raise ProductionAnalysisError("PROXY_UPSTREAM_NOT_COMPLETED", f"Unexpected response status: {parsed.get('status')!r}")
    text = _extract_responses_output_text(parsed, run_auth=run_auth)
    return hashlib.sha256(text.encode("utf-8")).hexdigest(), _normalize_usage(parsed.get("usage"))


def _read_validated_openai_sse(
    stream: http.client.HTTPResponse,
    *,
    run_auth: ProductionProxyRunAuth,
) -> tuple[bytes, int, str, dict[str, int] | None]:
    """Read and strictly validate every OpenAI Responses SSE frame before releasing anything to client."""
    payload = bytearray()
    frame_start = 0
    count = 0
    result_digest: str | None = None
    usage: dict[str, int] | None = None
    deltas: list[str] = []
    done_text: str | None = None

    while line := stream.readline(run_auth.max_response_bytes - len(payload) + 1):
        payload.extend(line)
        if len(payload) > run_auth.max_response_bytes:
            raise ProductionAnalysisError("PROXY_RESPONSE_TOO_LARGE", "SSE stream exceeded response byte limit")
        if line not in (b"\n", b"\r\n"):
            if result_digest is not None:
                raise ProductionAnalysisError("PROXY_SSE_AFTER_TERMINAL", "Unexpected frame after response.completed")
            if len(payload) - frame_start > run_auth.max_sse_frame_bytes + 2:
                raise ProductionAnalysisError("PROXY_SSE_FRAME_TOO_LARGE", "SSE frame exceeded byte limit")
            continue
        raw = payload[frame_start : -len(line)]
        frame_start = len(payload)
        if not raw:
            continue
        if count >= run_auth.max_sse_frames:
            raise ProductionAnalysisError("PROXY_SSE_FRAME_LIMIT_EXCEEDED", "SSE frame count limit exceeded")
        try:
            block = raw.decode("utf-8").replace("\r\n", "\n").removesuffix("\n")
        except UnicodeDecodeError as exc:
            raise ProductionAnalysisError("PROXY_BAD_SSE_UTF8", "Invalid UTF-8 in SSE frame") from exc
        if len(block.encode("utf-8")) > run_auth.max_sse_frame_bytes:
            raise ProductionAnalysisError("PROXY_SSE_FRAME_TOO_LARGE", "SSE frame exceeded byte limit")
        idx = count
        count += 1
        event_name: str | None = None
        data_lines: list[str] = []
        for sline in block.split("\n"):
            if sline.startswith(":"):
                continue
            if sline.startswith("event:"):
                event_name = sline[len("event:") :].strip()
            elif sline.startswith("data:"):
                data_lines.append(sline[len("data:") :].strip())
            else:
                raise ProductionAnalysisError("PROXY_BAD_SSE_LINE", f"Malformed SSE line in frame {idx}")
        if not data_lines:
            raise ProductionAnalysisError("PROXY_BAD_SSE_DATA", f"Missing data line in SSE frame {idx}")
        data_str = "\n".join(data_lines)
        if data_str == "[DONE]":
            raise ProductionAnalysisError("PROXY_SSE_UNEXPECTED_DONE_MARKER", "Unexpected legacy [DONE] marker")
        try:
            data_obj = load_strict_json_bytes(data_str.encode("utf-8"), label=f"sse_frame_{idx}")
        except Exception as exc:
            raise ProductionAnalysisError("PROXY_BAD_SSE_JSON", f"Malformed JSON in SSE frame {idx}") from exc
        if not isinstance(data_obj, dict):
            raise ProductionAnalysisError("PROXY_BAD_SSE_JSON", f"SSE frame {idx} data must be a JSON object")
        frame_type = data_obj.get("type")
        if event_name is not None and frame_type is not None and event_name != frame_type:
            raise ProductionAnalysisError("PROXY_BAD_SSE_EVENT_MISMATCH", "SSE event header does not match data.type")
        effective_type = frame_type or event_name
        if effective_type == "error" or "error" in data_obj:
            raise ProductionAnalysisError("PROXY_SSE_ERROR_FRAME", "Upstream emitted SSE error frame")
        if not isinstance(effective_type, str) or effective_type not in ALLOWED_SSE_EVENT_TYPES:
            raise ProductionAnalysisError("PROXY_SSE_DISALLOWED_EVENT", f"Disallowed SSE event: {effective_type!r}")
        if "tool_calls" in data_obj or "function_call" in data_obj:
            raise ProductionAnalysisError("PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN", "Tool call field forbidden in SSE frame")
        if "item" in data_obj:
            item = data_obj["item"]
            if (
                not isinstance(item, dict)
                or item.get("type") != "message"
                or item.get("tool_calls")
                or item.get("function_call") is not None
            ):
                raise ProductionAnalysisError("PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN", "Non-message or tool item forbidden in SSE")
        if effective_type == "response.output_text.delta":
            delta = data_obj.get("delta")
            if done_text is not None or not isinstance(delta, str):
                raise ProductionAnalysisError("PROXY_SSE_INVALID_DELTA", "Invalid or late text delta")
            deltas.append(delta)
        elif effective_type == "response.output_text.done":
            if done_text is not None or not deltas or data_obj.get("text") != "".join(deltas):
                raise ProductionAnalysisError("PROXY_SSE_TEXT_MISMATCH", "Inconsistent or repeated text completion")
            done_text = data_obj["text"]
        elif effective_type == "response.completed":
            resp_obj = data_obj.get("response")
            if not isinstance(resp_obj, dict) or resp_obj.get("status") != "completed":
                raise ProductionAnalysisError("PROXY_SSE_INCOMPLETE_TERMINAL", "response.completed missing completed status")
            text = _extract_responses_output_text(resp_obj, run_auth=run_auth)
            if done_text != text:
                raise ProductionAnalysisError("PROXY_SSE_TEXT_MISMATCH", "Terminal text differs from streamed text")
            result_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            usage = _normalize_usage(resp_obj.get("usage"))

    if frame_start != len(payload):
        raise ProductionAnalysisError("PROXY_SSE_INCOMPLETE_TERMINAL", "Unterminated trailing SSE frame")
    if not count:
        raise ProductionAnalysisError("PROXY_EMPTY_SSE", "Upstream emitted zero SSE frames")
    if result_digest is None:
        raise ProductionAnalysisError("PROXY_SSE_MISSING_TERMINAL", "SSE stream missing response.completed")
    return bytes(payload), count, result_digest, usage


class _UnixThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class UdsAuthProxyServer:
    """Production host UDS authentication proxy with Option A tool stripping & DeepSeek local shim."""

    def __init__(
        self,
        *,
        socket_path: Path,
        run_auth: ProductionProxyRunAuth,
        upstream: UpstreamEndpointConfig,
        credential_provider: Callable[[], str],
        peer_inspector: Callable[[socket.socket], PeerIdentity] | None = None,
        require_linux_peer_check: bool = True,
        socket_mode: int = 0o660,
        dns_resolver: Callable[[str, int], list[str]] | None = None,
        extra_allowed_client_headers: frozenset[str] = frozenset(),
    ) -> None:
        upstream.validate()
        if not callable(credential_provider):
            raise ProductionAnalysisError("PROXY_INVALID_CREDENTIAL_PROVIDER", "credential_provider must be callable")
        self.socket_path = Path(socket_path)
        self.run_auth = run_auth
        self.upstream = upstream
        self._credential_provider = credential_provider
        self._peer_inspector = peer_inspector or read_linux_uds_peer_identity
        self.require_linux_peer_check = bool(require_linux_peer_check)
        self.socket_mode = int(socket_mode)
        self._dns_resolver = dns_resolver
        self._allowed_client_headers = frozenset(ALLOWED_CLIENT_HEADERS) | validate_extra_client_headers(
            extra_allowed_client_headers
        )
        self._listener_identity = (run_auth.run_id, run_auth.epoch, run_auth.worker_uid, run_auth.worker_gid)
        self._lock = threading.Lock()
        self.audit_events: list[ProductionProxyAuditEvent] = []
        self._server: _UnixThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def revoke(self) -> None:
        with self._lock:
            self.run_auth.revoked = True

    def _open_upstream_connection(self) -> http.client.HTTPConnection:
        if self.upstream.scheme == "https":
            return _PinnedPublicHTTPSConnection(
                self.upstream.host,
                self.upstream.port,
                timeout=float(self.upstream.timeout_sec),
                dns_resolver=self._dns_resolver,
            )
        return http.client.HTTPConnection(
            self.upstream.host,
            self.upstream.port,
            timeout=float(self.upstream.timeout_sec),
        )

    def _resolve_upstream_credential(self) -> str:
        try:
            cred = self._credential_provider()
        except Exception as exc:
            raise ProductionAnalysisError("PROXY_CREDENTIAL_UNAVAILABLE", "Host credential provider failed") from exc
        if (
            not isinstance(cred, str)
            or not cred.strip()
            or any(ch in "\r\n\x00" for ch in cred)
        ):
            raise ProductionAnalysisError("PROXY_CREDENTIAL_INVALID", "Host credential provider returned invalid secret")
        return cred

    def start(self) -> Path:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.is_symlink():
            raise ProductionAnalysisError("SYMLINK_REJECTED", "Proxy socket path must not be a symlink")
        if self.socket_path.exists():
            self.socket_path.unlink()

        outer = self

        class _ProxyHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json_error(
                self,
                status: int,
                code: str,
                message: str,
                *,
                req_bytes: int = 0,
                stripped_tools: int = 0,
                forwarded: bool = False,
                peer_linux_ok: bool = False,
                instructions_replaced: bool = False,
                redact_secret: str | None = None,
            ) -> None:
                safe_msg = message
                if redact_secret:
                    safe_msg = safe_msg.replace(redact_secret, "[redacted]")
                if outer.run_auth.dummy_client_token:
                    safe_msg = safe_msg.replace(outer.run_auth.dummy_client_token, "[redacted]")
                payload = json.dumps({"error": {"code": code, "message": safe_msg}}, separators=(",", ":")).encode(
                    "utf-8"
                )
                with outer._lock:
                    outer.audit_events.append(
                        ProductionProxyAuditEvent(
                            outcome="rejected",
                            reason_code=code,
                            http_status=status,
                            provider_protocol=outer.upstream.provider_protocol,
                            method=self.command,
                            path=self.path,
                            request_bytes=req_bytes,
                            response_bytes=len(payload),
                            sse_frames=0,
                            stripped_tool_count=stripped_tools,
                            forwarded_to_upstream=forwarded,
                            peer_verified_by_linux_kernel=peer_linux_ok,
                            instructions_replaced=instructions_replaced,
                        )
                    )
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()

            def _check_peer(self) -> PeerIdentity:
                peer = outer._peer_inspector(self.connection)
                auth = outer.run_auth
                if outer.require_linux_peer_check and (
                    outer._peer_inspector is not read_linux_uds_peer_identity or not peer.verified_by_linux_kernel
                ):
                    raise ProductionAnalysisError(
                        "PROXY_LINUX_PEERCRED_UNAVAILABLE",
                        "Linux kernel SO_PEERCRED verification is required",
                    )
                if peer.uid is None or peer.uid != auth.worker_uid:
                    raise ProductionAnalysisError("PROXY_PEER_UID_MISMATCH", "Peer UID does not match sandbox worker")
                if peer.gid is None or peer.gid != auth.worker_gid:
                    raise ProductionAnalysisError("PROXY_PEER_GID_MISMATCH", "Peer GID does not match sandbox worker")
                if auth.expected_cgroup_suffix is not None:
                    expected_cg = f"0::/omanalysis.slice/{auth.expected_cgroup_suffix}"
                    if peer.cgroup != expected_cg:
                        raise ProductionAnalysisError(
                            "PROXY_PEER_CGROUP_MISMATCH",
                            "Peer cgroup does not match active sandbox unit",
                        )
                return peer

            def _handle_request(self) -> None:
                req_bytes = 0
                stripped_tools = 0
                peer_linux_ok = False
                forwarded = False
                instructions_replaced = False
                ephemeral_secret: str | None = None
                try:
                    peer = self._check_peer()
                    peer_linux_ok = (
                        outer._peer_inspector is read_linux_uds_peer_identity and peer.verified_by_linux_kernel
                    )

                    if self.command == "CONNECT":
                        raise ProductionAnalysisError("PROXY_CONNECT_FORBIDDEN", "HTTP CONNECT tunneling is forbidden")
                    if self.command != "POST":
                        raise ProductionAnalysisError("PROXY_METHOD_FORBIDDEN", f"Method {self.command!r} is forbidden")
                    if self.path != "/v1/responses":
                        raise ProductionAnalysisError(
                            "PROXY_PATH_FORBIDDEN",
                            "Only exact path '/v1/responses' is permitted",
                        )

                    host_headers = self.headers.get_all("Host") or []
                    if len(host_headers) != 1:
                        raise ProductionAnalysisError("PROXY_HOST_MISMATCH", "Expected single Host header")
                    host_raw = host_headers[0].strip()
                    host_only = host_raw.split(":", 1)[0].lower() if host_raw else ""
                    if host_only not in outer.run_auth.expected_host_values:
                        raise ProductionAnalysisError("PROXY_HOST_MISMATCH", "Disallowed Host header")

                    if self.headers.get("Transfer-Encoding") is not None:
                        raise ProductionAnalysisError(
                            "PROXY_CHUNKED_REQUEST_FORBIDDEN",
                            "Chunked request encoding is forbidden",
                        )
                    for hdr_name in self.headers.keys():
                        if hdr_name.lower() not in outer._allowed_client_headers:
                            raise ProductionAnalysisError("PROXY_HEADER_FORBIDDEN", f"Disallowed header: {hdr_name}")

                    auth_headers = self.headers.get_all("Authorization") or []
                    if len(auth_headers) != 1:
                        raise ProductionAnalysisError(
                            "PROXY_CLIENT_AUTH_INVALID",
                            "Client must authenticate with a single dummy Authorization header",
                        )
                    auth_hdr = auth_headers[0].strip()
                    expected_dummy = f"Bearer {outer.run_auth.dummy_client_token}"
                    if not hmac.compare_digest(auth_hdr, expected_dummy):
                        raise ProductionAnalysisError(
                            "PROXY_CLIENT_AUTH_INVALID",
                            "Client must authenticate with the single-run dummy token only",
                        )

                    cl_headers = self.headers.get_all("Content-Length") or []
                    if len(cl_headers) == 0:
                        raise ProductionAnalysisError("PROXY_CONTENT_LENGTH_REQUIRED", "Content-Length is required")
                    if len(cl_headers) > 1:
                        raise ProductionAnalysisError(
                            "PROXY_DUPLICATE_CONTENT_LENGTH",
                            "Multiple Content-Length headers are forbidden",
                        )
                    raw_len = cl_headers[0]
                    try:
                        content_length = int(raw_len)
                    except ValueError as exc:
                        raise ProductionAnalysisError("PROXY_INVALID_CONTENT_LENGTH", "Invalid Content-Length") from exc
                    if content_length <= 0 or content_length > outer.run_auth.max_request_bytes:
                        raise ProductionAnalysisError(
                            "PROXY_REQUEST_SIZE_INVALID",
                            f"Request body size out of bounds (1..{outer.run_auth.max_request_bytes})",
                        )
                    body_bytes = self.rfile.read(content_length)
                    req_bytes = len(body_bytes)
                    if req_bytes != content_length:
                        raise ProductionAnalysisError("PROXY_TRUNCATED_REQUEST", "Truncated request body")

                    try:
                        raw_payload = load_strict_json_bytes(body_bytes, label="responses_request.json")
                    except Exception as exc:
                        raise ProductionAnalysisError("PROXY_INVALID_JSON", f"Strict JSON parse failed: {exc}") from exc

                    sanitized_responses, client_stream, stripped_tools = sanitize_responses_request_option_a(
                        raw_payload,
                        run_auth=outer.run_auth,
                    )
                    instructions_replaced = True

                    if outer.upstream.provider_protocol == "deepseek_chat_completions":
                        outbound_obj = translate_responses_to_deepseek_chat(sanitized_responses)
                        try:
                            validate_egress_payload(
                                outbound_obj,
                                context="question",
                                forbidden_literals=outer.run_auth.real_account_labels,
                                max_text_length=max(4096, outer.run_auth.max_request_bytes),
                                allow_newlines=True,
                            )
                        except AnalysisExportError as exc:
                            raise ProductionAnalysisError(
                                f"PROXY_EGRESS_BLOCKED:{exc.code}",
                                f"Egress safety blocked translated chat request ({exc.code})",
                            ) from exc
                        upstream_expected_ct = "application/json"
                    else:
                        outbound_obj = sanitized_responses
                        upstream_expected_ct = "text/event-stream" if client_stream else "application/json"

                    outbound_bytes = canonical_json_bytes(outbound_obj)
                    if len(outbound_bytes) > outer.run_auth.max_request_bytes:
                        raise ProductionAnalysisError(
                            "PROXY_REQUEST_SIZE_INVALID",
                            "Sanitized outbound request exceeds max_request_bytes",
                        )

                    # Atomic quota/deadline/revocation reservation before calling upstream.
                    with outer._lock:
                        auth = outer.run_auth
                        if (auth.run_id, auth.epoch, auth.worker_uid, auth.worker_gid) != outer._listener_identity:
                            raise ProductionAnalysisError("PROXY_EPOCH_MISMATCH", "Listener authorization changed")
                        if auth.revoked:
                            raise ProductionAnalysisError("PROXY_RUN_REVOKED", "Run authorization has been revoked")
                        if time.monotonic() > auth.deadline_monotonic:
                            raise ProductionAnalysisError("PROXY_DEADLINE_EXCEEDED", "Run deadline has expired")
                        if auth.request_count >= auth.max_requests:
                            raise ProductionAnalysisError(
                                "PROXY_REQUEST_LIMIT_EXCEEDED",
                                f"Request count limit ({auth.max_requests}) exhausted",
                            )
                        auth.request_count += 1

                    ephemeral_secret = outer._resolve_upstream_credential()
                    host_header = (
                        outer.upstream.host
                        if (outer.upstream.scheme == "https" and outer.upstream.port == 443)
                        else f"{outer.upstream.host}:{outer.upstream.port}"
                    )
                    upstream_headers = {
                        "Host": host_header,
                        "Content-Type": "application/json",
                        "Content-Length": str(len(outbound_bytes)),
                        "Authorization": f"Bearer {ephemeral_secret}",
                        "Accept": upstream_expected_ct,
                        "Connection": "close",
                    }

                    conn = outer._open_upstream_connection()
                    try:
                        with outer._lock:
                            outer.run_auth.upstream_forwarded_count += 1
                        forwarded = True
                        conn.request("POST", outer.upstream.path, body=outbound_bytes, headers=upstream_headers)
                        upstream_resp = conn.getresponse()
                        upstream_status = int(upstream_resp.status)
                        upstream_ct = (upstream_resp.getheader("Content-Type") or "").lower()
                        upstream_base_ct = upstream_ct.partition(";")[0].strip()

                        with upstream_resp:
                            if 300 <= upstream_status < 400:
                                raise ProductionAnalysisError(
                                    "PROXY_UPSTREAM_REDIRECT_FORBIDDEN",
                                    f"Upstream redirect {upstream_status} is forbidden",
                                )
                            if upstream_status != 200:
                                raise ProductionAnalysisError(
                                    f"PROXY_UPSTREAM_HTTP_{upstream_status}",
                                    f"Upstream rejected request with HTTP {upstream_status}",
                                )
                            if upstream_base_ct != upstream_expected_ct:
                                raise ProductionAnalysisError(
                                    "PROXY_UPSTREAM_CONTENT_TYPE_FORBIDDEN",
                                    "Upstream Content-Type does not match expected protocol format",
                                )

                            if outer.upstream.provider_protocol == "openai_responses" and client_stream:
                                client_resp_bytes, sse_frames, result_sha256, usage = _read_validated_openai_sse(
                                    upstream_resp,
                                    run_auth=outer.run_auth,
                                )
                                client_resp_ct = "text/event-stream; charset=utf-8"
                            else:
                                raw_upstream = upstream_resp.read(outer.run_auth.max_response_bytes + 1)
                                if len(raw_upstream) > outer.run_auth.max_response_bytes:
                                    raise ProductionAnalysisError(
                                        "PROXY_RESPONSE_TOO_LARGE",
                                        f"Upstream response exceeded {outer.run_auth.max_response_bytes} bytes",
                                    )
                                if upstream_resp.length:
                                    raise ProductionAnalysisError(
                                        "PROXY_UPSTREAM_TRUNCATED",
                                        "Incomplete HTTP response body from upstream",
                                    )
                                if outer.upstream.provider_protocol == "deepseek_chat_completions":
                                    text, result_sha256, usage, resp_id = validate_deepseek_chat_response_bytes(
                                        raw_upstream,
                                        run_auth=outer.run_auth,
                                    )
                                    if client_stream:
                                        client_resp_bytes, sse_frames = build_responses_sse_from_text(
                                            text,
                                            response_id=resp_id,
                                            usage=usage,
                                        )
                                        client_resp_ct = "text/event-stream; charset=utf-8"
                                    else:
                                        client_resp_bytes = build_responses_json_from_text(
                                            text,
                                            response_id=resp_id,
                                            usage=usage,
                                        )
                                        sse_frames = 0
                                        client_resp_ct = "application/json"
                                else:
                                    result_sha256, usage = _validate_openai_responses_json(
                                        raw_upstream,
                                        run_auth=outer.run_auth,
                                    )
                                    client_resp_bytes = raw_upstream
                                    sse_frames = 0
                                    client_resp_ct = "application/json"
                    except ProductionAnalysisError:
                        raise
                    except TimeoutError as exc:
                        raise ProductionAnalysisError("PROXY_UPSTREAM_TIMEOUT", "Upstream request timed out") from exc
                    except (OSError, http.client.HTTPException) as exc:
                        raise ProductionAnalysisError(
                            "PROXY_UPSTREAM_CONNECTION_ERROR",
                            f"Upstream connection error ({type(exc).__name__})",
                        ) from exc
                    finally:
                        conn.close()

                    if len(client_resp_bytes) > outer.run_auth.max_response_bytes:
                        raise ProductionAnalysisError(
                            "PROXY_RESPONSE_TOO_LARGE",
                            "Translated response exceeds max_response_bytes",
                        )

                    # Re-check revocation and deadline before emitting anything to client.
                    with outer._lock:
                        auth = outer.run_auth
                        if (auth.run_id, auth.epoch, auth.worker_uid, auth.worker_gid) != outer._listener_identity:
                            raise ProductionAnalysisError("PROXY_EPOCH_MISMATCH", "Listener authorization changed")
                        if auth.revoked:
                            raise ProductionAnalysisError("PROXY_RUN_REVOKED", "Run revoked during upstream call")
                        if time.monotonic() > auth.deadline_monotonic:
                            raise ProductionAnalysisError("PROXY_DEADLINE_EXCEEDED", "Run deadline expired during upstream call")
                        outer.audit_events.append(
                            ProductionProxyAuditEvent(
                                outcome="allowed",
                                reason_code="OK",
                                http_status=200,
                                provider_protocol=outer.upstream.provider_protocol,
                                method=self.command,
                                path=self.path,
                                request_bytes=req_bytes,
                                response_bytes=len(client_resp_bytes),
                                sse_frames=sse_frames,
                                stripped_tool_count=stripped_tools,
                                forwarded_to_upstream=True,
                                peer_verified_by_linux_kernel=peer_linux_ok,
                                result_sha256=result_sha256,
                                input_tokens=(usage or {}).get("input_tokens"),
                                output_tokens=(usage or {}).get("output_tokens"),
                                total_tokens=(usage or {}).get("total_tokens"),
                                instructions_replaced=instructions_replaced,
                            )
                        )

                    self.send_response(200)
                    self.send_header("Content-Type", client_resp_ct)
                    self.send_header("Content-Length", str(len(client_resp_bytes)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(client_resp_bytes)
                    self.wfile.flush()

                except ProductionAnalysisError as exc:
                    status = 403
                    if exc.code == "PROXY_REQUEST_LIMIT_EXCEEDED":
                        status = 429
                    elif exc.code == "PROXY_UPSTREAM_TIMEOUT":
                        status = 504
                    elif exc.code in {"PROXY_METHOD_FORBIDDEN", "PROXY_CONNECT_FORBIDDEN"}:
                        status = 405
                    elif exc.code in {
                        "PROXY_INVALID_JSON",
                        "PROXY_INVALID_PAYLOAD",
                        "PROXY_CONTENT_LENGTH_REQUIRED",
                        "PROXY_DUPLICATE_CONTENT_LENGTH",
                        "PROXY_INVALID_CONTENT_LENGTH",
                        "PROXY_REQUEST_SIZE_INVALID",
                        "PROXY_TRUNCATED_REQUEST",
                        "PROXY_CHUNKED_REQUEST_FORBIDDEN",
                    }:
                        status = 400
                    elif (
                        exc.code.startswith("PROXY_UPSTREAM_")
                        or exc.code.startswith("PROXY_BAD_")
                        or exc.code.startswith("PROXY_SSE_")
                        or exc.code.startswith("PROXY_RESPONSE_")
                        or exc.code.startswith("PROXY_RESULT_SCHEMA_")
                        or exc.code.startswith("PROXY_CREDENTIAL_")
                    ):
                        status = 502
                    self._send_json_error(
                        status,
                        exc.code,
                        exc.message,
                        req_bytes=req_bytes,
                        stripped_tools=stripped_tools,
                        forwarded=forwarded,
                        peer_linux_ok=peer_linux_ok,
                        instructions_replaced=instructions_replaced,
                        redact_secret=ephemeral_secret,
                    )

            def do_POST(self) -> None:
                self._handle_request()

            def do_GET(self) -> None:
                self._handle_request()

            def do_PUT(self) -> None:
                self._handle_request()

            def do_DELETE(self) -> None:
                self._handle_request()

            def do_CONNECT(self) -> None:
                self._handle_request()

        self._server = _UnixThreadingHTTPServer(str(self.socket_path), _ProxyHandler)
        os.chmod(self.socket_path, self.socket_mode)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.socket_path

    def stop(self) -> None:
        self.revoke()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        if self.socket_path.exists() and not self.socket_path.is_symlink():
            try:
                self.socket_path.unlink()
            except OSError:
                pass


__all__ = [
    "ALLOWED_CLIENT_HEADERS",
    "ALLOWED_INCOMING_RESPONSES_KEYS",
    "ALLOWED_PROTOCOL_PATHS",
    "ALLOWED_PROVIDER_PROTOCOLS",
    "ALLOWED_SHIM_CONTENT_PART_TYPES",
    "ALLOWED_SHIM_INPUT_ROLES",
    "CODEX_STRIPPED_CLIENT_HEADERS",
    "CODEX_STRIPPED_RESPONSES_KEYS",
    "CONTROLLED_ANALYSIS_SYSTEM_INSTRUCTIONS",
    "DEFAULT_ALLOWED_UPSTREAM_HOSTS",
    "FORBIDDEN_CLIENT_RESPONSES_KEYS",
    "OPTION_A_STRIPPED_CLIENT_KEYS",
    "PeerIdentity",
    "ProductionProxyAuditEvent",
    "ProductionProxyRunAuth",
    "ProviderProtocol",
    "UdsAuthProxyServer",
    "UpstreamEndpointConfig",
    "build_responses_json_from_text",
    "build_responses_sse_from_text",
    "generate_one_time_dummy_token",
    "read_linux_uds_peer_identity",
    "sanitize_responses_request_option_a",
    "translate_responses_to_deepseek_chat",
    "validate_deepseek_chat_response_bytes",
    "validate_extra_client_headers",
]
