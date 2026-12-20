"""Phase 1b-1 host UDS proxy: API key injection and OpenAI Responses <-> DeepSeek Chat Completions shim.

Design scope:
- Listens on a per-run Unix Domain Socket and replaces the client's dummy bearer token with the real upstream
  credential obtained via a host-side callback right before the upstream call. Real secrets never enter the
  sandbox, logs, error responses, or audit records.
- Supports OpenAI native ``POST /v1/responses`` passthrough and DeepSeek ``POST /v1/chat/completions``
  bidirectional protocol translation (including standard ``function`` tools, ``tool_calls`` -> ``function_call``,
  and ``function_call_output`` -> ``role: "tool"``). Non-``function`` Responses-only built-in tools are skipped
  during DeepSeek translation so real Codex 0.128.0 requests never trigger HTTP 400.
- Keeps clean upstream transport safety: server-side allowlisted HTTPS endpoint, TLS>=1.2 SNI verification,
  non-public DNS IP rejection, no 3xx redirect following, and bounded request/response sizes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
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
    canonical_json_bytes,
    load_strict_json_bytes,
)
from src.application.analysis.production_baseline import (
    PRODUCTION_RUNTIME_MAX_SEC,
    ProductionAnalysisError,
)
from src.application.analysis.trial_1b0.sandbox_spec import (
    SAFE_MODEL_ID_RE,
    Trial1b0Error,
    validate_trial_run_id,
)


ProviderProtocol = Literal["openai_responses", "deepseek_chat_completions"]

ALLOWED_PROVIDER_PROTOCOLS = frozenset({"openai_responses", "deepseek_chat_completions"})
DEFAULT_ALLOWED_UPSTREAM_HOSTS = frozenset({"api.deepseek.com", "api.openai.com"})
ALLOWED_PROTOCOL_PATHS: dict[str, frozenset[str]] = {
    "openai_responses": frozenset({"/v1/responses"}),
    "deepseek_chat_completions": frozenset({"/v1/chat/completions", "/chat/completions"}),
}
ALLOWED_SHIM_INPUT_ROLES = frozenset({"system", "developer", "user", "assistant"})
ALLOWED_SHIM_CONTENT_PART_TYPES = frozenset({"input_text", "output_text", "text"})


def generate_one_time_dummy_token() -> str:
    """Generate a single-run one-time dummy bearer token for sandbox -> local UDS proxy auth."""
    return f"dummy-{secrets.token_hex(16)}"


def _is_safe_ascii_hostname(host: str) -> bool:
    if not isinstance(host, str) or not (1 <= len(host) <= 253):
        return False
    if host != host.lower() or host.endswith(".") or host.startswith("."):
        return False
    for label in host.split("."):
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
    """HTTPS connection that resolves DNS, blocks non-public IPs, and enforces TLS>=1.2 SNI."""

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
    """Single-run authorization & quota state for the host UDS proxy."""

    run_id: str
    allowed_models: frozenset[str]
    dummy_client_token: str | None = field(default_factory=generate_one_time_dummy_token)
    epoch: int = 1
    upstream_model_override: str | None = None
    max_requests: int = 16
    max_request_bytes: int = 1048576
    max_response_bytes: int = 1048576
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
        if self.dummy_client_token is not None and (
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
    forwarded_to_upstream: bool
    result_sha256: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None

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
            "forwarded_to_upstream": self.forwarded_to_upstream,
            "result_sha256": self.result_sha256,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, Mapping):
                continue
            ptype = part.get("type")
            if ptype in ALLOWED_SHIM_CONTENT_PART_TYPES and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif ptype == "refusal" and isinstance(part.get("refusal"), str):
                parts.append(part["refusal"])
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"))


def _stringify_tool_arguments(raw_args: Any) -> str:
    if isinstance(raw_args, str):
        return raw_args
    if raw_args is None:
        return "{}"
    return json.dumps(raw_args, ensure_ascii=False, separators=(",", ":"))


def _stringify_tool_output(raw_output: Any) -> str:
    if isinstance(raw_output, str):
        return raw_output
    if raw_output is None:
        return ""
    if isinstance(raw_output, list):
        text_parts: list[str] = []
        all_text = True
        for part in raw_output:
            if (
                isinstance(part, Mapping)
                and part.get("type") in ALLOWED_SHIM_CONTENT_PART_TYPES
                and isinstance(part.get("text"), str)
            ):
                text_parts.append(part["text"])
            else:
                all_text = False
                break
        if all_text and text_parts:
            return "\n".join(text_parts)
    return json.dumps(raw_output, ensure_ascii=False, separators=(",", ":"))


def _translate_tools_for_deepseek(raw_tools: Any) -> tuple[list[dict[str, Any]], set[str]]:
    """Translate Responses tools to standard Chat Completions function tools, skipping non-function built-ins."""
    if not isinstance(raw_tools, list):
        return [], set()
    translated: list[dict[str, Any]] = []
    names: set[str] = set()
    for tool in raw_tools:
        if not isinstance(tool, Mapping) or tool.get("type") != "function":
            # DeepSeek /v1/chat/completions only accepts standard type="function" tools;
            # skip Responses-only tool types (e.g. custom / apply_patch / web_search / view_image) without error.
            continue
        nested = tool.get("function")
        source = nested if isinstance(nested, Mapping) else tool
        name = source.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        func_obj: dict[str, Any] = {"name": name}
        desc = source.get("description")
        if isinstance(desc, str):
            func_obj["description"] = desc
        params = source.get("parameters")
        if isinstance(params, Mapping):
            func_obj["parameters"] = dict(params)
        else:
            func_obj["parameters"] = {"type": "object", "properties": {}}
        translated.append({"type": "function", "function": func_obj})
        names.add(name)
    return translated, names


def _translate_tool_choice_for_deepseek(raw_choice: Any, valid_tool_names: set[str]) -> Any:
    if not valid_tool_names or raw_choice is None:
        return None
    if isinstance(raw_choice, str) and raw_choice in {"auto", "none", "required"}:
        return raw_choice
    if isinstance(raw_choice, Mapping) and raw_choice.get("type") == "function":
        nested = raw_choice.get("function")
        fn_name = nested.get("name") if isinstance(nested, Mapping) else raw_choice.get("name")
        if isinstance(fn_name, str) and fn_name in valid_tool_names:
            return {"type": "function", "function": {"name": fn_name}}
    return None


def translate_responses_to_deepseek_chat(
    responses_payload: Mapping[str, Any],
    *,
    model_override: str | None = None,
) -> dict[str, Any]:
    """Translate an OpenAI ``/v1/responses`` payload into DeepSeek ``/v1/chat/completions`` format.

    - Passes ``instructions`` through intact as a leading ``system`` message.
    - Translates message items, ``function_call`` items (grouped into assistant ``tool_calls``), and
      ``function_call_output`` items (into ``role: "tool"`` messages), maintaining strict
      ``assistant(tool_calls)`` -> ``tool`` adjacency and filtering orphan tool outputs.
    - Translates standard ``type == "function"`` tools into nested Chat Completions ``tools`` and skips
      Responses-only non-function tool types so DeepSeek never returns HTTP 400.
    - Preserves ``text.format.type == "json_schema"`` by injecting the schema constraint into the leading
      system prompt and guaranteeing ``"JSON"`` appears in messages whenever ``response_format=json_object``.
    - Quietly ignores unknown top-level Responses fields.
    """
    if not isinstance(responses_payload, Mapping):
        raise ProductionAnalysisError("PROXY_INVALID_PAYLOAD", "Request body must be a JSON object")

    model = model_override or responses_payload.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ProductionAnalysisError("PROXY_INVALID_PAYLOAD", "Request must include a non-empty 'model'")

    system_messages: list[dict[str, Any]] = []
    conv_messages: list[dict[str, Any]] = []
    instructions = responses_payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        system_messages.append({"role": "system", "content": instructions})

    pending_tool_call_ids: set[str] = set()
    active_assistant_idx: int | None = None
    last_tool_insert_idx: int | None = None

    def _finalize_pending_tool_calls() -> None:
        nonlocal active_assistant_idx, last_tool_insert_idx
        if active_assistant_idx is not None and pending_tool_call_ids:
            # Drop unfulfilled tool_calls so DeepSeek never rejects dangling tool_call_ids.
            asst = conv_messages[active_assistant_idx]
            kept = [tc for tc in asst.get("tool_calls", []) if tc["id"] not in pending_tool_call_ids]
            if kept:
                asst["tool_calls"] = kept
            else:
                asst.pop("tool_calls", None)
                if asst.get("content") is None:
                    conv_messages.pop(active_assistant_idx)
        pending_tool_call_ids.clear()
        active_assistant_idx = None
        last_tool_insert_idx = None

    inp = responses_payload.get("input")
    if isinstance(inp, str):
        if inp.strip():
            conv_messages.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for idx, item in enumerate(inp):
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if item_type == "function_call":
                name = item.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue
                call_id = str(item.get("call_id") or item.get("id") or f"call_{idx}")
                tc = {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": _stringify_tool_arguments(item.get("arguments")),
                    },
                }
                if (
                    active_assistant_idx is not None
                    and last_tool_insert_idx == active_assistant_idx
                ):
                    conv_messages[active_assistant_idx].setdefault("tool_calls", []).append(tc)
                elif conv_messages and conv_messages[-1].get("role") == "assistant" and not conv_messages[-1].get("tool_calls"):
                    active_assistant_idx = len(conv_messages) - 1
                    last_tool_insert_idx = active_assistant_idx
                    conv_messages[active_assistant_idx]["tool_calls"] = [tc]
                else:
                    _finalize_pending_tool_calls()
                    conv_messages.append({"role": "assistant", "content": None, "tool_calls": [tc]})
                    active_assistant_idx = len(conv_messages) - 1
                    last_tool_insert_idx = active_assistant_idx
                pending_tool_call_ids.add(call_id)
            elif item_type == "function_call_output":
                call_id = item.get("call_id") or item.get("id")
                if not isinstance(call_id, str) or not call_id.strip():
                    continue
                if call_id not in pending_tool_call_ids or last_tool_insert_idx is None:
                    # Drop orphan function_call_output with no matching active function_call.
                    continue
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": _stringify_tool_output(item.get("output")),
                }
                insert_at = last_tool_insert_idx + 1
                conv_messages.insert(insert_at, tool_msg)
                last_tool_insert_idx = insert_at
                pending_tool_call_ids.discard(call_id)
                if not pending_tool_call_ids:
                    active_assistant_idx = None
                    last_tool_insert_idx = None
            elif item_type in (None, "message"):
                raw_role = item.get("role")
                if raw_role not in ALLOWED_SHIM_INPUT_ROLES:
                    continue
                text = _extract_content_text(item.get("content"))
                if raw_role in {"system", "developer"}:
                    # Keep all system/developer directives at the front so mid-conversation
                    # developer notes never violate DeepSeek's role ordering rules.
                    system_messages.append({"role": "system", "content": text})
                    continue
                if raw_role == "assistant" and active_assistant_idx is not None and pending_tool_call_ids:
                    # Merge intervening assistant text into the active assistant(tool_calls) turn
                    # so tool responses stay strictly adjacent after assistant(tool_calls).
                    existing = conv_messages[active_assistant_idx].get("content")
                    if text:
                        conv_messages[active_assistant_idx]["content"] = (
                            f"{existing}\n{text}" if isinstance(existing, str) and existing else text
                        )
                    continue
                _finalize_pending_tool_calls()
                conv_messages.append({"role": str(raw_role), "content": text})
            # Unsupported Responses-only items (e.g. reasoning, item_reference) are quietly skipped.
    elif inp is not None:
        raise ProductionAnalysisError("PROXY_INVALID_INPUT", "Request 'input' must be a string or list")

    _finalize_pending_tool_calls()
    messages = [*system_messages, *conv_messages]

    if not messages:
        raise ProductionAnalysisError("PROXY_SHIM_EMPTY_MESSAGES", "Translated chat messages list is empty")

    chat_payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
    }

    translated_tools, valid_tool_names = _translate_tools_for_deepseek(responses_payload.get("tools"))
    if translated_tools:
        chat_payload["tools"] = translated_tools
        translated_choice = _translate_tool_choice_for_deepseek(
            responses_payload.get("tool_choice"), valid_tool_names
        )
        if translated_choice is not None:
            chat_payload["tool_choice"] = translated_choice
        parallel_tc = responses_payload.get("parallel_tool_calls")
        if isinstance(parallel_tc, bool):
            chat_payload["parallel_tool_calls"] = parallel_tc

    max_tok = responses_payload.get("max_output_tokens")
    if isinstance(max_tok, int) and not isinstance(max_tok, bool) and max_tok >= 1:
        chat_payload["max_tokens"] = max_tok

    for numeric_key in ("temperature", "top_p"):
        val = responses_payload.get(numeric_key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            chat_payload[numeric_key] = val

    text_cfg = responses_payload.get("text")
    if isinstance(text_cfg, Mapping):
        fmt = text_cfg.get("format")
        if isinstance(fmt, Mapping) and fmt.get("type") in {"json_schema", "json_object"}:
            fmt_type = fmt.get("type")
            if fmt_type == "json_schema" and isinstance(fmt.get("schema"), Mapping):
                schema_name = fmt.get("name")
                schema_label = f" ({schema_name})" if isinstance(schema_name, str) and schema_name.strip() else ""
                compact_schema = json.dumps(dict(fmt["schema"]), ensure_ascii=False, separators=(",", ":"))
                schema_directive = (
                    f"Respond strictly with valid JSON matching JSON Schema{schema_label} "
                    f"with no markdown wrapper:\n{compact_schema}"
                )
                if messages[0]["role"] == "system":
                    messages[0] = {
                        "role": "system",
                        "content": f"{messages[0]['content']}\n\n{schema_directive}",
                    }
                else:
                    messages.insert(0, {"role": "system", "content": schema_directive})
            if not any("json" in str(m.get("content") or "").lower() for m in messages):
                # DeepSeek requires the word 'json' in messages whenever response_format=json_object.
                if messages[0]["role"] == "system":
                    messages[0] = {
                        "role": "system",
                        "content": f"{messages[0]['content']}\n\nRespond with valid JSON.",
                    }
                else:
                    messages.insert(0, {"role": "system", "content": "Respond with valid JSON."})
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


def _incomplete_details_from_finish_reason(finish_reason: Any) -> dict[str, str] | None:
    if finish_reason == "length":
        return {"reason": "max_output_tokens"}
    if finish_reason == "content_filter":
        return {"reason": "content_filter"}
    return None


def translate_deepseek_chat_response_bytes(
    raw_bytes: bytes,
    *,
    fallback_response_id: str = "resp_shim",
) -> tuple[list[dict[str, Any]], str | None, dict[str, int] | None, str, dict[str, str] | None]:
    """Translate DeepSeek ``/v1/chat/completions`` JSON into OpenAI Responses output items.

    Supports assistant text messages, ``tool_calls`` -> ``function_call`` items, ``reasoning_content`` fallback
    for reasoning models, and maps ``finish_reason`` (``length``/``content_filter``) to ``incomplete_details``.
    Returns ``(output_items, text_sha256_or_none, usage, response_id, incomplete_details)``.
    """
    try:
        parsed = load_strict_json_bytes(raw_bytes, label="deepseek_chat_response.json")
    except Exception as exc:
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_JSON", f"Upstream returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Upstream chat response must be an object")

    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Expected at least one choice in chat response")
    choice = choices[0]

    message = choice.get("message")
    if not isinstance(message, dict):
        raise ProductionAnalysisError("PROXY_BAD_UPSTREAM_RESPONSE", "Choice missing message object")

    raw_id = parsed.get("id")
    resp_id = raw_id if isinstance(raw_id, str) and 1 <= len(raw_id) <= 128 else fallback_response_id
    incomplete_details = _incomplete_details_from_finish_reason(choice.get("finish_reason"))
    item_status = "incomplete" if incomplete_details is not None else "completed"

    output_items: list[dict[str, Any]] = []
    text_sha256: str | None = None

    content = message.get("content")
    if isinstance(content, str) and content:
        text_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        output_items.append(
            {
                "id": f"msg_{resp_id}",
                "type": "message",
                "role": "assistant",
                "status": item_status,
                "content": [{"type": "output_text", "text": content}],
            }
        )

    raw_tool_calls = message.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        for idx, tc in enumerate(raw_tool_calls):
            if not isinstance(tc, Mapping):
                continue
            func = tc.get("function")
            if not isinstance(func, Mapping):
                continue
            name = func.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            raw_call_id = tc.get("id")
            call_id = str(raw_call_id) if isinstance(raw_call_id, str) and raw_call_id.strip() else f"call_{resp_id}_{idx}"
            fc_id = call_id if call_id.startswith("fc_") else f"fc_{call_id}"
            output_items.append(
                {
                    "id": fc_id,
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": _stringify_tool_arguments(func.get("arguments")),
                    "status": item_status,
                }
            )

    if not output_items:
        reasoning_content = message.get("reasoning_content")
        if isinstance(reasoning_content, str) and reasoning_content.strip():
            text_sha256 = hashlib.sha256(reasoning_content.encode("utf-8")).hexdigest()
            output_items.append(
                {
                    "id": f"msg_{resp_id}",
                    "type": "message",
                    "role": "assistant",
                    "status": item_status,
                    "content": [{"type": "output_text", "text": reasoning_content}],
                }
            )

    if not output_items:
        raise ProductionAnalysisError(
            "PROXY_BAD_UPSTREAM_RESPONSE",
            "Assistant message contained neither text content nor valid tool_calls",
        )

    usage = _normalize_usage(parsed.get("usage"))
    return output_items, text_sha256, usage, resp_id, incomplete_details


def build_responses_json_from_output(
    output_items: list[dict[str, Any]],
    *,
    response_id: str,
    usage: Mapping[str, int] | None = None,
    incomplete_details: Mapping[str, Any] | None = None,
) -> bytes:
    """Wrap Responses output items (message and/or function_call) into an OpenAI /v1/responses JSON envelope."""
    envelope: dict[str, Any] = {
        "id": response_id,
        "object": "response",
        "status": "incomplete" if incomplete_details is not None else "completed",
        "output": output_items,
    }
    if incomplete_details is not None:
        envelope["incomplete_details"] = dict(incomplete_details)
    if usage:
        envelope["usage"] = dict(usage)
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build_responses_sse_from_output(
    output_items: list[dict[str, Any]],
    *,
    response_id: str,
    usage: Mapping[str, int] | None = None,
    chunk_size: int = 1024,
    incomplete_details: Mapping[str, Any] | None = None,
) -> tuple[bytes, int]:
    """Wrap Responses output items (message and/or function_call) into a canonical OpenAI /v1/responses SSE stream."""
    terminal_status = "incomplete" if incomplete_details is not None else "completed"
    terminal_event = "response.incomplete" if incomplete_details is not None else "response.completed"
    final_resp: dict[str, Any] = {
        "id": response_id,
        "object": "response",
        "status": terminal_status,
        "output": output_items,
    }
    if incomplete_details is not None:
        final_resp["incomplete_details"] = dict(incomplete_details)
    if usage:
        final_resp["usage"] = dict(usage)

    in_progress_resp = {"id": response_id, "object": "response", "status": "in_progress", "output": []}
    events: list[tuple[str, dict[str, Any]]] = [
        ("response.created", {"type": "response.created", "response": in_progress_resp}),
        ("response.in_progress", {"type": "response.in_progress", "response": in_progress_resp}),
    ]
    step = max(1, int(chunk_size))

    for out_idx, item in enumerate(output_items):
        item_type = item.get("type")
        if item_type == "message":
            msg_id = str(item.get("id") or f"msg_{response_id}_{out_idx}")
            text = ""
            content_list = item.get("content")
            if isinstance(content_list, list) and content_list and isinstance(content_list[0], Mapping):
                text = str(content_list[0].get("text") or "")
            events.append(
                (
                    "response.output_item.added",
                    {
                        "type": "response.output_item.added",
                        "output_index": out_idx,
                        "item": {
                            "id": msg_id,
                            "type": "message",
                            "role": "assistant",
                            "status": "in_progress",
                            "content": [],
                        },
                    },
                )
            )
            events.append(
                (
                    "response.content_part.added",
                    {
                        "type": "response.content_part.added",
                        "item_id": msg_id,
                        "output_index": out_idx,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": ""},
                    },
                )
            )
            for offset in range(0, len(text), step):
                events.append(
                    (
                        "response.output_text.delta",
                        {
                            "type": "response.output_text.delta",
                            "item_id": msg_id,
                            "output_index": out_idx,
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
                            "output_index": out_idx,
                            "content_index": 0,
                            "text": text,
                        },
                    ),
                    (
                        "response.content_part.done",
                        {
                            "type": "response.content_part.done",
                            "item_id": msg_id,
                            "output_index": out_idx,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": text},
                        },
                    ),
                    (
                        "response.output_item.done",
                        {
                            "type": "response.output_item.done",
                            "output_index": out_idx,
                            "item": item,
                        },
                    ),
                ]
            )
        elif item_type == "function_call":
            fc_id = str(item.get("id") or f"fc_{response_id}_{out_idx}")
            call_id = str(item.get("call_id") or fc_id)
            name = str(item.get("name") or "")
            arguments = str(item.get("arguments") or "")
            events.append(
                (
                    "response.output_item.added",
                    {
                        "type": "response.output_item.added",
                        "output_index": out_idx,
                        "item": {
                            "id": fc_id,
                            "type": "function_call",
                            "call_id": call_id,
                            "name": name,
                            "arguments": "",
                            "status": "in_progress",
                        },
                    },
                )
            )
            for offset in range(0, len(arguments), step):
                events.append(
                    (
                        "response.function_call_arguments.delta",
                        {
                            "type": "response.function_call_arguments.delta",
                            "item_id": fc_id,
                            "output_index": out_idx,
                            "delta": arguments[offset : offset + step],
                        },
                    )
                )
            events.extend(
                [
                    (
                        "response.function_call_arguments.done",
                        {
                            "type": "response.function_call_arguments.done",
                            "item_id": fc_id,
                            "output_index": out_idx,
                            "arguments": arguments,
                        },
                    ),
                    (
                        "response.output_item.done",
                        {
                            "type": "response.output_item.done",
                            "output_index": out_idx,
                            "item": item,
                        },
                    ),
                ]
            )

    events.append((terminal_event, {"type": terminal_event, "response": final_resp}))

    parts: list[str] = []
    for seq, (ev_name, ev_data) in enumerate(events):
        framed = dict(ev_data)
        framed["sequence_number"] = seq
        parts.append(f"event: {ev_name}\n")
        parts.append(f"data: {json.dumps(framed, ensure_ascii=False, separators=(',', ':'))}\n\n")
    return "".join(parts).encode("utf-8"), len(events)


def build_responses_json_from_text(
    text: str,
    *,
    response_id: str,
    usage: Mapping[str, int] | None = None,
) -> bytes:
    """Wrap assistant text into an OpenAI /v1/responses JSON envelope."""
    return build_responses_json_from_output(
        [
            {
                "id": f"msg_{response_id}",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
        response_id=response_id,
        usage=usage,
    )


def build_responses_sse_from_text(
    text: str,
    *,
    response_id: str,
    usage: Mapping[str, int] | None = None,
    chunk_size: int = 1024,
) -> tuple[bytes, int]:
    """Wrap assistant text into a canonical OpenAI /v1/responses SSE stream."""
    return build_responses_sse_from_output(
        [
            {
                "id": f"msg_{response_id}",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text}],
            }
        ],
        response_id=response_id,
        usage=usage,
        chunk_size=chunk_size,
    )


def _extract_responses_metadata_from_obj(resp_obj: Mapping[str, Any]) -> tuple[str | None, dict[str, int] | None]:
    """Best-effort extraction of final output_text sha256 and usage from an OpenAI Responses object."""
    text_sha256: str | None = None
    output = resp_obj.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, Mapping) or item.get("type") != "message":
                continue
            content = item.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, Mapping) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                        text_sha256 = hashlib.sha256(part["text"].encode("utf-8")).hexdigest()
    return text_sha256, _normalize_usage(resp_obj.get("usage"))


def _inspect_openai_responses_payload(
    raw_bytes: bytes,
    *,
    is_sse: bool,
) -> tuple[int, str | None, dict[str, int] | None]:
    """Best-effort extraction of (sse_frames, result_sha256, usage) for OpenAI /v1/responses passthrough."""
    if not is_sse:
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            return 0, None, None
        if not isinstance(parsed, Mapping):
            return 0, None, None
        digest, usage = _extract_responses_metadata_from_obj(parsed)
        return 0, digest, usage

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return 0, None, None

    frames = 0
    digest: str | None = None
    usage: dict[str, int] | None = None
    for block in text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        frames += 1
        data_lines = [line[len("data:") :].strip() for line in block.split("\n") if line.startswith("data:")]
        if not data_lines:
            continue
        data_str = "\n".join(data_lines)
        if data_str == "[DONE]":
            continue
        try:
            ev = json.loads(data_str)
        except Exception:
            continue
        if isinstance(ev, Mapping) and ev.get("type") == "response.completed" and isinstance(ev.get("response"), Mapping):
            digest, usage = _extract_responses_metadata_from_obj(ev["response"])
    return frames, digest, usage


def _summarize_upstream_error_body(raw_error: bytes) -> str:
    """Extract a bounded, clean summary (<=256 chars) from an upstream non-200 error body."""
    if not raw_error:
        return ""
    try:
        parsed = json.loads(raw_error.decode("utf-8", errors="replace"))
    except Exception:
        text = " ".join(raw_error.decode("utf-8", errors="replace").split())
        return text[:256]
    if isinstance(parsed, Mapping):
        err = parsed.get("error")
        if isinstance(err, Mapping):
            parts: list[str] = []
            for key in ("type", "code", "message"):
                val = err.get(key)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
            if parts:
                return ": ".join(parts)[:256]
        msg = parsed.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()[:256]
    return ""


def _read_http_request_body(handler: BaseHTTPRequestHandler, *, max_bytes: int) -> bytes:
    """Read HTTP/1.1 request body supporting both Content-Length and Transfer-Encoding: chunked."""
    te_values = [v.lower() for v in (handler.headers.get_all("Transfer-Encoding") or [])]
    if any("chunked" in v for v in te_values):
        buf = bytearray()
        while True:
            size_line = handler.rfile.readline(128)
            if not size_line:
                raise ProductionAnalysisError("PROXY_TRUNCATED_REQUEST", "Truncated chunked request body")
            size_str = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_str, 16)
            except ValueError as exc:
                raise ProductionAnalysisError("PROXY_INVALID_CHUNK_SIZE", "Invalid chunk size") from exc
            if chunk_size < 0:
                raise ProductionAnalysisError("PROXY_INVALID_CHUNK_SIZE", "Negative chunk size")
            if chunk_size == 0:
                # Consume optional trailer headers until blank line.
                while True:
                    trailer = handler.rfile.readline(4096)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            if len(buf) + chunk_size > max_bytes:
                raise ProductionAnalysisError(
                    "PROXY_REQUEST_SIZE_INVALID",
                    f"Request body size exceeds {max_bytes} bytes",
                )
            chunk = handler.rfile.read(chunk_size)
            if len(chunk) != chunk_size:
                raise ProductionAnalysisError("PROXY_TRUNCATED_REQUEST", "Truncated chunked request body")
            buf.extend(chunk)
            crlf = handler.rfile.readline(4)
            if crlf not in (b"\r\n", b"\n"):
                raise ProductionAnalysisError("PROXY_TRUNCATED_REQUEST", "Missing CRLF after chunk")
        if not buf:
            raise ProductionAnalysisError("PROXY_REQUEST_SIZE_INVALID", "Request body must be non-empty")
        return bytes(buf)

    cl_headers = handler.headers.get_all("Content-Length") or []
    if len(cl_headers) == 0:
        raise ProductionAnalysisError("PROXY_CONTENT_LENGTH_REQUIRED", "Content-Length is required")
    if len(cl_headers) > 1:
        raise ProductionAnalysisError("PROXY_DUPLICATE_CONTENT_LENGTH", "Multiple Content-Length headers are forbidden")
    try:
        content_length = int(cl_headers[0])
    except ValueError as exc:
        raise ProductionAnalysisError("PROXY_INVALID_CONTENT_LENGTH", "Invalid Content-Length") from exc
    if content_length <= 0 or content_length > max_bytes:
        raise ProductionAnalysisError(
            "PROXY_REQUEST_SIZE_INVALID",
            f"Request body size out of bounds (1..{max_bytes})",
        )
    body_bytes = handler.rfile.read(content_length)
    if len(body_bytes) != content_length:
        raise ProductionAnalysisError("PROXY_TRUNCATED_REQUEST", "Truncated request body")
    return body_bytes


class _UnixThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class UdsAuthProxyServer:
    """Host UDS proxy performing API key injection and Responses <-> DeepSeek Chat Completions translation."""

    def __init__(
        self,
        *,
        socket_path: Path,
        run_auth: ProductionProxyRunAuth,
        upstream: UpstreamEndpointConfig,
        credential_provider: Callable[[], str],
        socket_mode: int = 0o660,
        dns_resolver: Callable[[str, int], list[str]] | None = None,
    ) -> None:
        upstream.validate()
        if not callable(credential_provider):
            raise ProductionAnalysisError("PROXY_INVALID_CREDENTIAL_PROVIDER", "credential_provider must be callable")
        self.socket_path = Path(socket_path)
        self.run_auth = run_auth
        self.upstream = upstream
        self._credential_provider = credential_provider
        self.socket_mode = int(socket_mode)
        self._dns_resolver = dns_resolver
        self._listener_identity = (run_auth.run_id, run_auth.epoch)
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
        if not isinstance(cred, str) or not cred.strip() or any(ch in "\r\n\x00" for ch in cred):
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
                forwarded: bool = False,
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
                            forwarded_to_upstream=forwarded,
                        )
                    )
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()

            def _handle_request(self) -> None:
                req_bytes = 0
                forwarded = False
                ephemeral_secret: str | None = None
                try:
                    if self.command == "CONNECT":
                        raise ProductionAnalysisError("PROXY_CONNECT_FORBIDDEN", "HTTP CONNECT tunneling is forbidden")
                    if self.command != "POST":
                        raise ProductionAnalysisError("PROXY_METHOD_FORBIDDEN", f"Method {self.command!r} is forbidden")
                    if self.path != "/v1/responses":
                        raise ProductionAnalysisError(
                            "PROXY_PATH_FORBIDDEN",
                            "Only exact path '/v1/responses' is permitted",
                        )

                    if outer.run_auth.dummy_client_token is not None:
                        auth_headers = self.headers.get_all("Authorization") or []
                        if len(auth_headers) != 1:
                            raise ProductionAnalysisError(
                                "PROXY_CLIENT_AUTH_INVALID",
                                "Client must authenticate with a single dummy Authorization header",
                            )
                        expected_dummy = f"Bearer {outer.run_auth.dummy_client_token}"
                        if not hmac.compare_digest(auth_headers[0].strip(), expected_dummy):
                            raise ProductionAnalysisError(
                                "PROXY_CLIENT_AUTH_INVALID",
                                "Client must authenticate with the single-run dummy token only",
                            )

                    body_bytes = _read_http_request_body(self, max_bytes=outer.run_auth.max_request_bytes)
                    req_bytes = len(body_bytes)

                    try:
                        raw_payload = load_strict_json_bytes(body_bytes, label="responses_request.json")
                    except Exception as exc:
                        raise ProductionAnalysisError("PROXY_INVALID_JSON", f"Strict JSON parse failed: {exc}") from exc
                    if not isinstance(raw_payload, dict):
                        raise ProductionAnalysisError("PROXY_INVALID_PAYLOAD", "Request body must be a JSON object")

                    model = raw_payload.get("model")
                    if not isinstance(model, str) or model not in outer.run_auth.allowed_models:
                        raise ProductionAnalysisError(
                            "PROXY_MODEL_NOT_ALLOWED",
                            "Requested model is not in the configured allowlist",
                        )
                    outbound_model = outer.run_auth.upstream_model_override or model

                    client_stream = bool(raw_payload.get("stream", False))

                    if outer.upstream.provider_protocol == "deepseek_chat_completions":
                        outbound_obj = translate_responses_to_deepseek_chat(
                            raw_payload,
                            model_override=outbound_model,
                        )
                        upstream_accept = "application/json"
                    else:
                        outbound_obj = dict(raw_payload)
                        outbound_obj["model"] = outbound_model
                        upstream_accept = "text/event-stream" if client_stream else "application/json"

                    outbound_bytes = canonical_json_bytes(outbound_obj)
                    if len(outbound_bytes) > outer.run_auth.max_request_bytes:
                        raise ProductionAnalysisError(
                            "PROXY_REQUEST_SIZE_INVALID",
                            "Translated outbound request exceeds max_request_bytes",
                        )

                    # Atomic quota/deadline/revocation reservation before calling upstream.
                    with outer._lock:
                        auth = outer.run_auth
                        if (auth.run_id, auth.epoch) != outer._listener_identity:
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
                        "Accept": upstream_accept,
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
                        upstream_ct = upstream_resp.getheader("Content-Type") or "application/json"
                        upstream_base_ct = upstream_ct.lower().partition(";")[0].strip()

                        with upstream_resp:
                            if 300 <= upstream_status < 400:
                                raise ProductionAnalysisError(
                                    "PROXY_UPSTREAM_REDIRECT_FORBIDDEN",
                                    f"Upstream redirect {upstream_status} is forbidden",
                                )
                            if upstream_status != 200:
                                raw_err = upstream_resp.read(4096)
                                err_summary = _summarize_upstream_error_body(raw_err)
                                detail_suffix = f": {err_summary}" if err_summary else ""
                                raise ProductionAnalysisError(
                                    f"PROXY_UPSTREAM_HTTP_{upstream_status}",
                                    f"Upstream rejected request with HTTP {upstream_status}{detail_suffix}",
                                    details={"upstream_status": upstream_status},
                                )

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
                                output_items, result_sha256, usage, resp_id, incomplete_details = (
                                    translate_deepseek_chat_response_bytes(
                                        raw_upstream,
                                        fallback_response_id=f"resp_shim_{outer.run_auth.run_id[:12]}",
                                    )
                                )
                                if client_stream:
                                    client_resp_bytes, sse_frames = build_responses_sse_from_output(
                                        output_items,
                                        response_id=resp_id,
                                        usage=usage,
                                        incomplete_details=incomplete_details,
                                    )
                                    client_resp_ct = "text/event-stream; charset=utf-8"
                                else:
                                    client_resp_bytes = build_responses_json_from_output(
                                        output_items,
                                        response_id=resp_id,
                                        usage=usage,
                                        incomplete_details=incomplete_details,
                                    )
                                    sse_frames = 0
                                    client_resp_ct = "application/json"
                            else:
                                is_sse = upstream_base_ct == "text/event-stream"
                                sse_frames, result_sha256, usage = _inspect_openai_responses_payload(
                                    raw_upstream,
                                    is_sse=is_sse,
                                )
                                client_resp_bytes = raw_upstream
                                client_resp_ct = upstream_ct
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

                    # Translated DeepSeek SSE repeats text across delta/done/part/item/completed (~5x);
                    # raw upstream bytes were already strictly bounded by max_response_bytes above.
                    max_framed_bytes = (
                        max(outer.run_auth.max_response_bytes * 6, 4 * 1024 * 1024)
                        if (outer.upstream.provider_protocol == "deepseek_chat_completions" and client_stream)
                        else outer.run_auth.max_response_bytes
                    )
                    if len(client_resp_bytes) > max_framed_bytes:
                        raise ProductionAnalysisError(
                            "PROXY_RESPONSE_TOO_LARGE",
                            "Translated response exceeds max_response_bytes",
                        )

                    with outer._lock:
                        auth = outer.run_auth
                        if (auth.run_id, auth.epoch) != outer._listener_identity:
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
                                forwarded_to_upstream=True,
                                result_sha256=result_sha256,
                                input_tokens=(usage or {}).get("input_tokens"),
                                output_tokens=(usage or {}).get("output_tokens"),
                                total_tokens=(usage or {}).get("total_tokens"),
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
                    upstream_http_status = exc.details.get("upstream_status")
                    if isinstance(upstream_http_status, int) and upstream_http_status in {400, 402, 422, 429}:
                        status = upstream_http_status
                    elif exc.code == "PROXY_REQUEST_LIMIT_EXCEEDED":
                        status = 429
                    elif exc.code == "PROXY_UPSTREAM_TIMEOUT":
                        status = 504
                    elif exc.code in {"PROXY_METHOD_FORBIDDEN", "PROXY_CONNECT_FORBIDDEN"}:
                        status = 405
                    elif exc.code in {
                        "PROXY_INVALID_JSON",
                        "PROXY_INVALID_PAYLOAD",
                        "PROXY_INVALID_INPUT",
                        "PROXY_SHIM_EMPTY_MESSAGES",
                        "PROXY_CONTENT_LENGTH_REQUIRED",
                        "PROXY_DUPLICATE_CONTENT_LENGTH",
                        "PROXY_INVALID_CONTENT_LENGTH",
                        "PROXY_INVALID_CHUNK_SIZE",
                        "PROXY_REQUEST_SIZE_INVALID",
                        "PROXY_TRUNCATED_REQUEST",
                    }:
                        status = 400
                    elif (
                        exc.code.startswith("PROXY_UPSTREAM_")
                        or exc.code.startswith("PROXY_BAD_")
                        or exc.code.startswith("PROXY_RESPONSE_")
                        or exc.code.startswith("PROXY_CREDENTIAL_")
                    ):
                        status = 502
                    self._send_json_error(
                        status,
                        exc.code,
                        exc.message,
                        req_bytes=req_bytes,
                        forwarded=forwarded,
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
    "ALLOWED_PROTOCOL_PATHS",
    "ALLOWED_PROVIDER_PROTOCOLS",
    "ALLOWED_SHIM_CONTENT_PART_TYPES",
    "ALLOWED_SHIM_INPUT_ROLES",
    "DEFAULT_ALLOWED_UPSTREAM_HOSTS",
    "ProductionProxyAuditEvent",
    "ProductionProxyRunAuth",
    "ProviderProtocol",
    "UdsAuthProxyServer",
    "UpstreamEndpointConfig",
    "build_responses_json_from_output",
    "build_responses_json_from_text",
    "build_responses_sse_from_output",
    "build_responses_sse_from_text",
    "generate_one_time_dummy_token",
    "translate_deepseek_chat_response_bytes",
    "translate_responses_to_deepseek_chat",
]
