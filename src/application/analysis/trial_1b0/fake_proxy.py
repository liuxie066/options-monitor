"""Stage 1b-0 offline auth-injecting fake reverse proxy (UDS) and fake model upstream server.

Scope boundary (Design v2 §4.1, §4.4, §9 T11):
- Offline trial harness ONLY: listens on a per-run UDS, terminates dummy client auth, enforces
  strict request/payload/limit/peer-credential/epoch/revocation/SSE validation, and forwards
  authorized requests to a local fake model upstream with a simulated fake upstream secret token.
- NEVER touches real credentials, real network endpoints, SQLite budget stores (1b-1), or IM IPC.
- On non-Linux platforms (e.g. macOS), never pretends OS-level Linux SO_PEERCRED + cgroupv2
  enforcement was verified; peer credential / cgroup inspectors can be injected for deterministic
  unit testing of T11 rejection branches, while live Linux OS verification remains explicitly unverified.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import socket
import socketserver
import struct
import sys
import threading
import time
from typing import Any

from src.application.analysis.contracts import (
    AnalysisExportError,
    canonical_json_sha256,
    load_strict_json_bytes,
)
from src.application.analysis.egress_guard import validate_egress_payload
from src.application.analysis.trial_1b0.sandbox_spec import (
    DUMMY_API_KEY_PLACEHOLDER,
    Trial1b0Error,
    validate_trial_run_id,
)


FAKE_UPSTREAM_TOKEN_DEFAULT = "fake-upstream-only-token-1b0-never-real"

ALLOWED_RESPONSES_TOP_KEYS = frozenset(
    {
        "model",
        "input",
        "instructions",
        "stream",
        "text",
        "max_output_tokens",
        "reasoning",
        "store",
    }
)

FORBIDDEN_RESPONSES_KEYS = frozenset(
    {
        "tools",
        "tool_choice",
        "functions",
        "function_call",
        "previous_response_id",
        "conversation",
        "attachments",
        "file_ids",
        "metadata",
        "user",
        "parallel_tool_calls",
        "mcp_servers",
        "background",
    }
)

ALLOWED_CLIENT_HEADERS = frozenset(
    {
        "host",
        "content-type",
        "content-length",
        "accept",
        "authorization",
        "user-agent",
        "connection",
        "accept-encoding",
    }
)

ALLOWED_SSE_EVENT_TYPES = frozenset(
    {
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_text.done",
        "response.content_part.done",
        "response.output_item.done",
        "response.completed",
    }
)

FORBIDDEN_OUTPUT_ITEM_TYPES = frozenset(
    {
        "function_call",
        "function_call_output",
        "computer_call",
        "computer_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "mcp_call",
        "mcp_list_tools",
        "mcp_approval_request",
        "web_search_call",
        "file_search_call",
        "code_interpreter_call",
        "local_shell_call",
    }
)


@dataclass(frozen=True)
class PeerIdentity:
    """Kernel-derived or test-injected peer identity for a UDS client connection."""

    pid: int | None
    uid: int | None
    gid: int | None
    cgroup: str | None
    verified_by_linux_kernel: bool


def read_linux_uds_peer_identity(conn: socket.socket) -> PeerIdentity:
    """Read Linux SO_PEERCRED + /proc/<pid>/cgroup on Linux; report unverified on non-Linux."""
    if sys.platform != "linux" or not hasattr(socket, "SO_PEERCRED"):
        return PeerIdentity(
            pid=None,
            uid=None,
            gid=None,
            cgroup=None,
            verified_by_linux_kernel=False,
        )
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, gid = struct.unpack("3i", raw)
    cgroup_text: str | None = None
    try:
        cgroup_text = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8", errors="strict").removesuffix("\n")
    except (OSError, UnicodeError):
        cgroup_text = None
    return PeerIdentity(
        pid=pid,
        uid=uid,
        gid=gid,
        cgroup=cgroup_text,
        verified_by_linux_kernel=bool(cgroup_text),
    )


@dataclass
class TrialProxyRunAuth:
    """Single-run authorization & policy state owned by the Stage 1b-0 fake reverse proxy."""

    run_id: str
    epoch: int
    worker_uid: int
    expected_cgroup_suffix: str
    pinned_model: str
    max_requests: int = 1
    max_request_bytes: int = 131072
    max_response_bytes: int = 262144
    max_sse_frames: int = 256
    max_sse_frame_bytes: int = 16384
    expected_host_values: frozenset[str] = frozenset({"127.0.0.1", "localhost"})
    expected_input_sha256: str | None = None
    expected_instructions_sha256: str | None = None
    dummy_client_token: str = DUMMY_API_KEY_PLACEHOLDER
    real_account_labels: tuple[str, ...] = ()
    deadline_monotonic: float = field(default_factory=lambda: time.monotonic() + 175.0)
    revoked: bool = False
    request_count: int = 0
    upstream_forwarded_count: int = 0

    def __post_init__(self) -> None:
        validate_trial_run_id(self.run_id)
        if not isinstance(self.epoch, int) or isinstance(self.epoch, bool) or self.epoch < 1:
            raise Trial1b0Error("INVALID_EPOCH", "epoch must be a positive integer")
        if self.max_requests < 1:
            raise Trial1b0Error("INVALID_MAX_REQUESTS", "max_requests must be >= 1")


@dataclass(frozen=True)
class CapturedUpstreamRequest:
    method: str
    path: str
    headers: dict[str, str]
    body_bytes: bytes
    body_json: Any


@dataclass(frozen=True)
class ProxyAuditEvent:
    outcome: str
    reason_code: str
    http_status: int
    method: str
    path: str
    request_bytes: int
    response_bytes: int
    sse_frames: int
    forwarded_to_upstream: bool
    peer_verified_by_linux_kernel: bool
    result_sha256: str | None = None


class FakeModelUpstreamServer:
    """Offline local fake OpenAI Responses API server for Stage 1b-0 trials (NO external network)."""

    def __init__(
        self,
        *,
        expected_upstream_token: str = FAKE_UPSTREAM_TOKEN_DEFAULT,
        handler: Callable[[CapturedUpstreamRequest], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        self.expected_upstream_token = expected_upstream_token
        self._handler = handler
        self._lock = threading.Lock()
        self.captured_requests: list[CapturedUpstreamRequest] = []
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.host = "127.0.0.1"
        self.port: int = 0

    def set_handler(self, handler: Callable[[CapturedUpstreamRequest], tuple[int, dict[str, str], bytes]]) -> None:
        with self._lock:
            self._handler = handler

    def start(self) -> tuple[str, int]:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _handle_any(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                parsed_body: Any = None
                if raw_body:
                    try:
                        parsed_body = json.loads(raw_body.decode("utf-8"))
                    except Exception:
                        parsed_body = None
                headers_lower = {k.lower(): v for k, v in self.headers.items()}
                req = CapturedUpstreamRequest(
                    method=self.command,
                    path=self.path,
                    headers=headers_lower,
                    body_bytes=raw_body,
                    body_json=parsed_body,
                )
                with outer._lock:
                    outer.captured_requests.append(req)
                    fn = outer._handler

                if fn is None:
                    status, resp_headers, body = (
                        500,
                        {"Content-Type": "application/json"},
                        b'{"error":"no_fake_upstream_handler_configured"}',
                    )
                else:
                    status, resp_headers, body = fn(req)

                self.send_response(status)
                has_len = any(k.lower() == "content-length" for k in resp_headers)
                for k, v in resp_headers.items():
                    self.send_header(k, v)
                if not has_len:
                    self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    self.wfile.write(body)
                self.wfile.flush()

            def do_POST(self) -> None:
                self._handle_any()

            def do_GET(self) -> None:
                self._handle_any()

            def do_PUT(self) -> None:
                self._handle_any()

            def do_DELETE(self) -> None:
                self._handle_any()

        self._server = HTTPServer((self.host, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.host, self.port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


def build_fake_responses_json(result_payload: Mapping[str, Any], *, response_id: str = "resp_trial_1b0_001") -> bytes:
    """Build a valid offline /v1/responses JSON body containing the single result JSON text."""
    text_blob = json.dumps(result_payload, ensure_ascii=False, separators=(",", ":"))
    envelope = {
        "id": response_id,
        "object": "response",
        "status": "completed",
        "output": [
            {
                "id": "msg_trial_1b0_001",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": text_blob,
                    }
                ],
            }
        ],
    }
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build_fake_responses_sse(
    result_payload: Mapping[str, Any],
    *,
    chunk_size: int = 128,
    response_id: str = "resp_trial_1b0_sse_001",
) -> bytes:
    """Build a valid offline /v1/responses SSE stream ending with response.completed."""
    text_blob = json.dumps(result_payload, ensure_ascii=False, separators=(",", ":"))
    events: list[tuple[str, dict[str, Any]]] = [
        ("response.created", {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}}),
        (
            "response.output_item.added",
            {
                "type": "response.output_item.added",
                "item": {"id": "msg_1", "type": "message", "role": "assistant", "status": "in_progress"},
            },
        ),
    ]
    for offset in range(0, len(text_blob), max(1, chunk_size)):
        delta = text_blob[offset : offset + max(1, chunk_size)]
        events.append(("response.output_text.delta", {"type": "response.output_text.delta", "delta": delta}))
    events.append(("response.output_text.done", {"type": "response.output_text.done", "text": text_blob}))
    events.append(
        (
            "response.output_item.done",
            {
                "type": "response.output_item.done",
                "item": {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed"},
            },
        )
    )
    events.append(
        (
            "response.completed",
            {
                "type": "response.completed",
                "response": {
                    "id": response_id,
                    "status": "completed",
                    "output": [
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": text_blob}],
                        }
                    ],
                },
            },
        )
    )
    lines: list[str] = []
    for ev_name, ev_data in events:
        lines.append(f"event: {ev_name}\n")
        lines.append(f"data: {json.dumps(ev_data, ensure_ascii=False, separators=(',', ':'))}\n\n")
    return "".join(lines).encode("utf-8")


def _read_validated_sse(
    stream: http.client.HTTPResponse,
    auth: TrialProxyRunAuth,
) -> tuple[bytes, int, str]:
    """Validate each frame before reading the next. Release nothing until clean EOF."""
    payload = bytearray()
    frame_start = 0
    count = 0
    result_digest = None
    deltas: list[str] = []
    done_text = None
    while line := stream.readline(auth.max_response_bytes - len(payload) + 1):
        payload.extend(line)
        if len(payload) > auth.max_response_bytes:
            raise Trial1b0Error("PROXY_RESPONSE_TOO_LARGE", "SSE exceeds response byte limit")
        if line not in (b"\n", b"\r\n"):
            if result_digest is not None:
                raise Trial1b0Error("PROXY_SSE_AFTER_TERMINAL", "Frame after response.completed")
            if len(payload) - frame_start > auth.max_sse_frame_bytes + 2:
                raise Trial1b0Error("PROXY_SSE_FRAME_TOO_LARGE", "SSE frame too large")
            continue
        raw = payload[frame_start:-len(line)]
        frame_start = len(payload)
        if not raw:
            continue
        if count >= auth.max_sse_frames:
            raise Trial1b0Error("PROXY_SSE_FRAME_LIMIT_EXCEEDED", "SSE frame count exceeded")
        try:
            block = raw.decode("utf-8").replace("\r\n", "\n").removesuffix("\n")
        except UnicodeDecodeError as exc:
            raise Trial1b0Error("PROXY_BAD_SSE_UTF8", "Invalid SSE UTF-8") from exc
        if len(block.encode("utf-8")) > auth.max_sse_frame_bytes:
            raise Trial1b0Error("PROXY_SSE_FRAME_TOO_LARGE", "SSE frame too large")
        idx = count
        count += 1
        event_name: str | None = None
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
            else:
                raise Trial1b0Error("PROXY_BAD_SSE_LINE", f"Malformed SSE line in frame {idx}")
        if not data_lines:
            raise Trial1b0Error("PROXY_BAD_SSE_DATA", f"Missing data line in SSE frame {idx}")
        data_str = "\n".join(data_lines)
        if data_str == "[DONE]":
            raise Trial1b0Error("PROXY_SSE_UNEXPECTED_DONE_MARKER", "Unexpected legacy [DONE] marker")
        try:
            data_obj = load_strict_json_bytes(data_str.encode("utf-8"), label=f"sse_frame_{idx}")
        except Exception as exc:
            raise Trial1b0Error("PROXY_BAD_SSE_JSON", f"Malformed JSON in SSE frame {idx}: {exc}") from exc
        if not isinstance(data_obj, dict):
            raise Trial1b0Error("PROXY_BAD_SSE_JSON", f"SSE frame {idx} data must be a JSON object")
        frame_type = data_obj.get("type")
        if event_name is not None and frame_type is not None and event_name != frame_type:
            raise Trial1b0Error("PROXY_BAD_SSE_EVENT_MISMATCH", "SSE event header does not match data.type")
        effective_type = frame_type or event_name
        if effective_type == "error" or "error" in data_obj:
            raise Trial1b0Error("PROXY_SSE_ERROR_FRAME", "Upstream emitted SSE error frame")
        if not isinstance(effective_type, str) or effective_type not in ALLOWED_SSE_EVENT_TYPES:
            raise Trial1b0Error(
                "PROXY_SSE_DISALLOWED_EVENT",
                f"Disallowed SSE event type: {effective_type!r}",
            )
        item = data_obj.get("item")
        if "item" in data_obj and (not isinstance(item, dict) or item.get("type") != "message"):
            raise Trial1b0Error(
                "PROXY_SSE_TOOL_EVENT_FORBIDDEN",
                "Expected a message item in SSE stream",
            )
        if effective_type == "response.output_text.delta":
            delta = data_obj.get("delta")
            if done_text is not None or not isinstance(delta, str):
                raise Trial1b0Error("PROXY_SSE_INVALID_DELTA", "Invalid or late text delta")
            deltas.append(delta)
        elif effective_type == "response.output_text.done":
            if done_text is not None or not deltas or data_obj.get("text") != "".join(deltas):
                raise Trial1b0Error("PROXY_SSE_TEXT_MISMATCH", "Inconsistent or repeated text completion")
            done_text = data_obj["text"]
        elif effective_type == "response.completed":
            resp_obj = data_obj.get("response")
            if not isinstance(resp_obj, dict) or resp_obj.get("status") != "completed":
                raise Trial1b0Error("PROXY_SSE_INCOMPLETE_TERMINAL", "response.completed missing completed status")
            text = _validated_result_text(resp_obj, real_account_labels=auth.real_account_labels)
            if done_text != text:
                raise Trial1b0Error("PROXY_SSE_TEXT_MISMATCH", "Terminal output differs from streamed text")
            result_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

    if frame_start != len(payload):
        raise Trial1b0Error("PROXY_SSE_INCOMPLETE_TERMINAL", "Unterminated SSE frame")
    if not count:
        raise Trial1b0Error("PROXY_EMPTY_SSE", "No frames")
    if result_digest is None:
        raise Trial1b0Error("PROXY_SSE_MISSING_TERMINAL", "SSE stream terminated without response.completed")
    return bytes(payload), count, result_digest


def _validated_result_text(resp_obj: Mapping[str, Any], *, real_account_labels: Sequence[str]) -> str:
    output = resp_obj.get("output")
    if not isinstance(output, list) or len(output) != 1 or not isinstance(output[0], dict):
        raise Trial1b0Error("PROXY_BAD_UPSTREAM_RESPONSE", "Expected one output message")
    item = output[0]
    if item.get("type") != "message":
        raise Trial1b0Error("PROXY_UPSTREAM_TOOL_OUTPUT_FORBIDDEN", "Expected a message")
    if item.get("role") != "assistant" or item.get("status") != "completed":
        raise Trial1b0Error("PROXY_BAD_UPSTREAM_RESPONSE", "Expected a completed assistant message")
    content = item.get("content")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        raise Trial1b0Error("PROXY_BAD_UPSTREAM_RESPONSE", "Expected one output part")
    text = content[0].get("text")
    if content[0].get("type") != "output_text" or not isinstance(text, str) or not text:
        raise Trial1b0Error("PROXY_BAD_UPSTREAM_RESPONSE", "Expected one result text")
    try:
        validate_egress_payload(
            {"response": text}, context="response", forbidden_literals=real_account_labels,
            max_text_length=65536, allow_newlines=True,
        )
    except AnalysisExportError as exc:
        raise Trial1b0Error(
            f"PROXY_RESPONSE_EGRESS_BLOCKED:{exc.code}", "Model response blocked by safety filter",
        ) from exc
    return text


def _validate_json_response_bytes(raw_bytes: bytes, *, real_account_labels: Sequence[str] = ()) -> str:
    try:
        parsed = load_strict_json_bytes(raw_bytes, label="upstream_response.json")
    except Exception as exc:
        raise Trial1b0Error("PROXY_BAD_UPSTREAM_JSON", f"Upstream returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise Trial1b0Error("PROXY_BAD_UPSTREAM_RESPONSE", "Upstream JSON response must be an object")
    if parsed.get("status") != "completed":
        raise Trial1b0Error("PROXY_UPSTREAM_NOT_COMPLETED", f"Unexpected response status: {parsed.get('status')!r}")
    text = _validated_result_text(parsed, real_account_labels=real_account_labels)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _UnixThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class TrialAuthProxyServer:
    """Offline per-run UDS reverse proxy enforcing Stage 1b-0 §4.1 / §4.4 / T11 rules."""

    def __init__(
        self,
        *,
        socket_path: Path,
        run_auth: TrialProxyRunAuth,
        upstream_host: str,
        upstream_port: int,
        upstream_token: str = FAKE_UPSTREAM_TOKEN_DEFAULT,
        upstream_timeout_sec: float = 5.0,
        peer_inspector: Callable[[socket.socket], PeerIdentity] | None = None,
        require_linux_peer_check: bool = False,
        expected_epoch_header: str | None = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.run_auth = run_auth
        self._listener_identity = (run_auth.run_id, run_auth.epoch, run_auth.worker_uid)
        self.upstream_host = upstream_host
        self.upstream_port = int(upstream_port)
        self._upstream_token = upstream_token
        self.upstream_timeout_sec = float(upstream_timeout_sec)
        self._peer_inspector = peer_inspector or read_linux_uds_peer_identity
        self.require_linux_peer_check = bool(require_linux_peer_check)
        self.expected_epoch_header = expected_epoch_header
        self._lock = threading.Lock()
        self.audit_events: list[ProxyAuditEvent] = []
        self._server: _UnixThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def revoke(self) -> None:
        with self._lock:
            self.run_auth.revoked = True

    def start(self) -> Path:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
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
                peer_linux_ok: bool = False,
            ) -> None:
                # Never echo secrets or raw bodies back in proxy error responses.
                safe_msg = message.replace(outer._upstream_token, "[redacted]")
                payload = json.dumps({"error": {"code": code, "message": safe_msg}}, separators=(",", ":")).encode(
                    "utf-8"
                )
                with outer._lock:
                    outer.audit_events.append(
                        ProxyAuditEvent(
                            outcome="rejected",
                            reason_code=code,
                            http_status=status,
                            method=self.command,
                            path=self.path,
                            request_bytes=req_bytes,
                            response_bytes=len(payload),
                            sse_frames=0,
                            forwarded_to_upstream=forwarded,
                            peer_verified_by_linux_kernel=peer_linux_ok,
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
                    raise Trial1b0Error("PROXY_LINUX_PEERCRED_UNAVAILABLE", "Kernel identity unavailable")
                if peer.uid is None or peer.uid != auth.worker_uid:
                    raise Trial1b0Error("PROXY_PEER_UID_MISMATCH", "Missing or mismatched worker UID")
                unit = f"om-analysis@{auth.run_id}.service"
                if not peer.cgroup or auth.expected_cgroup_suffix != unit or peer.cgroup != f"0::/omanalysis.slice/{unit}":
                    raise Trial1b0Error("PROXY_PEER_CGROUP_MISMATCH", "Missing or mismatched run cgroup")
                return peer

            def _handle_request(self) -> None:
                req_bytes = 0
                peer_linux_ok = False
                forwarded = False
                try:
                    peer = self._check_peer()
                    peer_linux_ok = outer._peer_inspector is read_linux_uds_peer_identity and peer.verified_by_linux_kernel

                    # Check method & target path strictly before reading/forwarding
                    if self.command == "CONNECT":
                        raise Trial1b0Error("PROXY_CONNECT_FORBIDDEN", "HTTP CONNECT tunneling is forbidden")
                    if self.command != "POST":
                        raise Trial1b0Error("PROXY_METHOD_FORBIDDEN", f"Method {self.command!r} is forbidden")
                    if "://" in self.path or self.path != "/v1/responses":
                        raise Trial1b0Error(
                            "PROXY_PATH_FORBIDDEN",
                            f"Only exact path '/v1/responses' is allowed, got {self.path!r}",
                        )

                    # Validate Host header (strip optional :port)
                    host_raw = (self.headers.get("Host") or "").strip()
                    host_only = host_raw.split(":", 1)[0].lower() if host_raw else ""
                    if host_only not in outer.run_auth.expected_host_values:
                        raise Trial1b0Error("PROXY_HOST_MISMATCH", f"Disallowed Host header: {host_raw!r}")

                    # Optional epoch check (for testing stale-epoch clients)
                    if outer.expected_epoch_header is not None:
                        sent_epoch = self.headers.get(outer.expected_epoch_header)
                        if sent_epoch is not None and sent_epoch != str(outer.run_auth.epoch):
                            raise Trial1b0Error("PROXY_EPOCH_MISMATCH", "Client epoch does not match active run epoch")

                    # Check client headers allowlist (allowing test epoch header if configured)
                    allowed_hdrs = set(ALLOWED_CLIENT_HEADERS)
                    if outer.expected_epoch_header is not None:
                        allowed_hdrs.add(outer.expected_epoch_header.lower())
                    for hdr_name in self.headers.keys():
                        if hdr_name.lower() not in allowed_hdrs:
                            raise Trial1b0Error("PROXY_HEADER_FORBIDDEN", f"Disallowed request header: {hdr_name}")

                    # Require dummy auth placeholder at proxy boundary; never accept real keys
                    auth_hdr = (self.headers.get("Authorization") or "").strip()
                    expected_dummy = f"Bearer {outer.run_auth.dummy_client_token}"
                    if auth_hdr != expected_dummy:
                        raise Trial1b0Error(
                            "PROXY_CLIENT_AUTH_INVALID",
                            "Client must authenticate to local proxy with dummy placeholder only",
                        )

                    # Read bounded request body
                    raw_len = self.headers.get("Content-Length")
                    if raw_len is None:
                        raise Trial1b0Error("PROXY_CONTENT_LENGTH_REQUIRED", "Content-Length header is required")
                    try:
                        content_length = int(raw_len)
                    except ValueError as exc:
                        raise Trial1b0Error("PROXY_INVALID_CONTENT_LENGTH", "Invalid Content-Length") from exc
                    if content_length <= 0 or content_length > outer.run_auth.max_request_bytes:
                        raise Trial1b0Error(
                            "PROXY_REQUEST_SIZE_INVALID",
                            f"Request body size {content_length} out of bounds (1..{outer.run_auth.max_request_bytes})",
                        )
                    body_bytes = self.rfile.read(content_length)
                    req_bytes = len(body_bytes)
                    if req_bytes != content_length:
                        raise Trial1b0Error("PROXY_TRUNCATED_REQUEST", "Truncated request body")

                    # Strict JSON parse & Responses API payload allowlist
                    try:
                        payload = load_strict_json_bytes(body_bytes, label="responses_request.json")
                    except Exception as exc:
                        raise Trial1b0Error("PROXY_INVALID_JSON", f"Strict JSON parse failed: {exc}") from exc
                    if not isinstance(payload, dict):
                        raise Trial1b0Error("PROXY_INVALID_PAYLOAD", "Request body must be a JSON object")

                    for forbidden_key in FORBIDDEN_RESPONSES_KEYS:
                        if forbidden_key in payload:
                            raise Trial1b0Error(
                                "PROXY_FORBIDDEN_FIELD",
                                f"Forbidden field in model request: {forbidden_key}",
                            )
                    extra_keys = sorted(set(payload.keys()) - ALLOWED_RESPONSES_TOP_KEYS)
                    if extra_keys:
                        raise Trial1b0Error("PROXY_UNKNOWN_FIELDS", f"Unknown top-level fields: {extra_keys}")

                    if payload.get("model") != outer.run_auth.pinned_model:
                        raise Trial1b0Error(
                            "PROXY_MODEL_MISMATCH",
                            f"Model must be pinned to {outer.run_auth.pinned_model!r}",
                        )
                    if payload.get("store", False) is not False:
                        raise Trial1b0Error("PROXY_STORE_FORBIDDEN", "Session storage (store=true) is forbidden")
                    stream = payload.get("stream", False)
                    if not isinstance(stream, bool):
                        raise Trial1b0Error("PROXY_INVALID_STREAM", "Expected a boolean stream flag")
                    expected_type = "text/event-stream" if stream else "application/json"
                    if "input" not in payload:
                        raise Trial1b0Error("PROXY_INPUT_REQUIRED", "Request must include 'input'")

                    # Verify input digest and fixed instructions digest if bound
                    if outer.run_auth.expected_input_sha256 is not None:
                        inp = payload["input"]
                        inp_sha = (
                            hashlib.sha256(inp.encode("utf-8")).hexdigest()
                            if isinstance(inp, str)
                            else canonical_json_sha256(inp)
                        )
                        if inp_sha != outer.run_auth.expected_input_sha256:
                            raise Trial1b0Error("PROXY_INPUT_DIGEST_MISMATCH", "Request input does not match bound task")
                    if outer.run_auth.expected_instructions_sha256 is not None:
                        instr = payload.get("instructions")
                        if not isinstance(instr, str):
                            raise Trial1b0Error("PROXY_INSTRUCTIONS_REQUIRED", "Pinned instructions are required")
                        if hashlib.sha256(instr.encode("utf-8")).hexdigest() != outer.run_auth.expected_instructions_sha256:
                            raise Trial1b0Error(
                                "PROXY_INSTRUCTIONS_DIGEST_MISMATCH",
                                "Request instructions digest mismatch",
                            )

                    # Second-line P1/T08 egress safety check inside proxy before forwarding
                    try:
                        validate_egress_payload(
                            payload,
                            context="question",
                            forbidden_literals=outer.run_auth.real_account_labels,
                            max_text_length=max(4096, outer.run_auth.max_request_bytes),
                            allow_newlines=True,
                        )
                    except AnalysisExportError as exc:
                        raise Trial1b0Error(
                            f"PROXY_EGRESS_BLOCKED:{exc.code}",
                            f"Egress safety blocked outbound request ({exc.code})",
                        ) from exc

                    # Check active state, deadline, and pre-reserve request counter R atomically
                    with outer._lock:
                        auth = outer.run_auth
                        if (auth.run_id, auth.epoch, auth.worker_uid) != outer._listener_identity:
                            raise Trial1b0Error("PROXY_EPOCH_MISMATCH", "Listener authorization changed")
                        if outer.run_auth.revoked:
                            raise Trial1b0Error("PROXY_RUN_REVOKED", "Run authorization has been revoked")
                        if time.monotonic() > outer.run_auth.deadline_monotonic:
                            raise Trial1b0Error("PROXY_DEADLINE_EXCEEDED", "Run deadline has expired")
                        if outer.run_auth.request_count >= outer.run_auth.max_requests:
                            raise Trial1b0Error(
                                "PROXY_REQUEST_LIMIT_EXCEEDED",
                                f"Request count limit R={outer.run_auth.max_requests} exhausted",
                            )
                        outer.run_auth.request_count += 1
                        outer.run_auth.upstream_forwarded_count += 1
                        forwarded = True

                    # Forward to local fake upstream with stripped client headers & injected fake upstream token
                    upstream_headers = {
                        "Host": f"{outer.upstream_host}:{outer.upstream_port}",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body_bytes)),
                        "Authorization": f"Bearer {outer._upstream_token}",
                        "Accept": expected_type,
                        "Connection": "close",
                    }
                    conn = http.client.HTTPConnection(
                        outer.upstream_host,
                        outer.upstream_port,
                        timeout=outer.upstream_timeout_sec,
                    )
                    try:
                        conn.request("POST", "/v1/responses", body=body_bytes, headers=upstream_headers)
                        upstream_resp = conn.getresponse()
                        upstream_status = int(upstream_resp.status)
                        upstream_ct = (upstream_resp.getheader("Content-Type") or "").lower()
                        sse_frames = 0
                        with upstream_resp:
                            if upstream_status == 200 and upstream_ct.partition(";")[0].strip() != expected_type:
                                raise Trial1b0Error(
                                    "PROXY_UPSTREAM_CONTENT_TYPE_FORBIDDEN", "Response format differs from request",
                                )
                            if upstream_status == 200 and stream:
                                resp_bytes, sse_frames, result_sha256 = _read_validated_sse(upstream_resp, outer.run_auth)
                            else:
                                resp_bytes = upstream_resp.read(outer.run_auth.max_response_bytes + 1)
                            if upstream_resp.length:
                                raise Trial1b0Error("PROXY_UPSTREAM_TRUNCATED", "Incomplete HTTP body")
                    except TimeoutError as exc:
                        raise Trial1b0Error("PROXY_UPSTREAM_TIMEOUT", "Fake upstream timed out") from exc
                    except (OSError, http.client.HTTPException) as exc:
                        raise Trial1b0Error("PROXY_UPSTREAM_CONNECTION_ERROR", f"Fake upstream error: {exc}") from exc
                    finally:
                        conn.close()

                    # Reject redirects (NEVER follow 3xx!) and non-200 errors (ZERO retry!)
                    if 300 <= upstream_status < 400:
                        raise Trial1b0Error(
                            "PROXY_UPSTREAM_REDIRECT_FORBIDDEN",
                            f"Upstream redirect {upstream_status} is forbidden",
                        )
                    if upstream_status != 200:
                        raise Trial1b0Error(
                            f"PROXY_UPSTREAM_HTTP_{upstream_status}",
                            f"Upstream rejected request with HTTP {upstream_status}",
                        )
                    if len(resp_bytes) > outer.run_auth.max_response_bytes:
                        raise Trial1b0Error(
                            "PROXY_RESPONSE_TOO_LARGE",
                            f"Upstream response exceeds {outer.run_auth.max_response_bytes} bytes",
                        )

                    if not stream:
                        result_sha256 = _validate_json_response_bytes(
                            resp_bytes, real_account_labels=outer.run_auth.real_account_labels,
                        )

                    # Re-check revocation/deadline before returning to client
                    with outer._lock:
                        auth = outer.run_auth
                        if (auth.run_id, auth.epoch, auth.worker_uid) != outer._listener_identity:
                            raise Trial1b0Error("PROXY_EPOCH_MISMATCH", "Listener authorization changed")
                        if outer.run_auth.revoked:
                            raise Trial1b0Error("PROXY_RUN_REVOKED", "Run revoked during upstream call")
                        if time.monotonic() > outer.run_auth.deadline_monotonic:
                            raise Trial1b0Error("PROXY_DEADLINE_EXCEEDED", "Deadline expired during upstream call")
                        outer.audit_events.append(
                            ProxyAuditEvent(
                                outcome="allowed",
                                reason_code="OK",
                                http_status=200,
                                method=self.command,
                                path=self.path,
                                request_bytes=req_bytes,
                                response_bytes=len(resp_bytes),
                                sse_frames=sse_frames,
                                result_sha256=result_sha256,
                                forwarded_to_upstream=True,
                                peer_verified_by_linux_kernel=peer_linux_ok,
                            )
                        )

                    self.send_response(200)
                    self.send_header("Content-Type", upstream_ct)
                    self.send_header("Content-Length", str(len(resp_bytes)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(resp_bytes)
                    self.wfile.flush()

                except Trial1b0Error as exc:
                    status = 403
                    if exc.code in {"PROXY_REQUEST_LIMIT_EXCEEDED"}:
                        status = 429
                    elif exc.code in {"PROXY_UPSTREAM_TIMEOUT"}:
                        status = 504
                    elif (
                        exc.code.startswith("PROXY_UPSTREAM_")
                        or exc.code.startswith("PROXY_BAD_")
                        or exc.code.startswith("PROXY_SSE_")
                        or exc.code.startswith("PROXY_RESPONSE_")
                    ):
                        status = 502
                    elif exc.code in {"PROXY_METHOD_FORBIDDEN", "PROXY_CONNECT_FORBIDDEN"}:
                        status = 405
                    elif exc.code in {"PROXY_INVALID_JSON", "PROXY_INVALID_PAYLOAD", "PROXY_CONTENT_LENGTH_REQUIRED", "PROXY_INVALID_CONTENT_LENGTH", "PROXY_REQUEST_SIZE_INVALID", "PROXY_TRUNCATED_REQUEST"}:
                        status = 400
                    self._send_json_error(
                        status,
                        exc.code,
                        exc.message,
                        req_bytes=req_bytes,
                        forwarded=forwarded,
                        peer_linux_ok=peer_linux_ok,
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
        os.chmod(self.socket_path, 0o660)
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
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass
