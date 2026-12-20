"""Offline loopback/UDS mock helpers for Mode B production wiring tests."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import socket
import threading
from typing import Any


@dataclass(frozen=True)
class CapturedUpstreamRequest:
    method: str
    path: str
    headers: dict[str, str]
    body_bytes: bytes
    body_json: Any


class FakeModelUpstreamServer:
    """Offline local fake upstream HTTP server for UDS proxy tests."""

    def __init__(
        self,
        *,
        expected_upstream_token: str = "fake-upstream-token",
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


def build_fake_responses_json(result_payload: Mapping[str, Any], *, response_id: str = "resp_test_001") -> bytes:
    text_blob = json.dumps(result_payload, ensure_ascii=False, separators=(",", ":"))
    envelope = {
        "id": response_id,
        "object": "response",
        "status": "completed",
        "output": [
            {
                "id": "msg_test_001",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text_blob}],
            }
        ],
    }
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build_fake_responses_sse(
    result_payload: Mapping[str, Any],
    *,
    chunk_size: int = 128,
    response_id: str = "resp_test_sse_001",
) -> bytes:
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
    return "".join(
        f"event: {ev_name}\ndata: {json.dumps(ev_data, ensure_ascii=False, separators=(',', ':'))}\n\n"
        for ev_name, ev_data in events
    ).encode("utf-8")


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection over a local Unix Domain Socket."""

    def __init__(self, socket_path: str, *, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self._socket_path)
        except Exception:
            sock.close()
            raise
        self.sock = sock


class LoopbackToUdsBridge:
    """Private 127.0.0.1 HTTP -> single-run UDS forwarder for Mode B tests."""

    def __init__(
        self,
        *,
        socket_path: Path,
        port: int = 0,
        max_request_bytes: int = 131072,
        max_response_bytes: int = 262144,
        uds_timeout_sec: float = 10.0,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.requested_port = int(port)
        self.max_request_bytes = int(max_request_bytes)
        self.max_response_bytes = int(max_response_bytes)
        self.uds_timeout_sec = float(uds_timeout_sec)
        self.host = "127.0.0.1"
        self.port: int = 0
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.forwarded_requests: int = 0
        self.rejected_requests: int = 0
        self.successful_requests = 0

    def start(self) -> tuple[str, int]:
        outer = self

        class _BridgeHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_err(self, status: int, code: str, message: str) -> None:
                with outer._lock:
                    outer.rejected_requests += 1
                body = json.dumps({"error": {"code": code, "message": message}}, separators=(",", ":")).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

            def _read_bounded_body(self) -> bytes | None:
                te_values = [v.lower() for v in (self.headers.get_all("Transfer-Encoding") or [])]
                if any("chunked" in v for v in te_values):
                    buf = bytearray()
                    while True:
                        size_line = self.rfile.readline(128)
                        if not size_line or not size_line.endswith(b"\n"):
                            self._send_err(400, "ADAPTER_BAD_CHUNKED_REQUEST", "Malformed chunk size line")
                            return None
                        try:
                            chunk_size = int(size_line.split(b";", 1)[0].strip(), 16)
                        except ValueError:
                            self._send_err(400, "ADAPTER_BAD_CHUNKED_REQUEST", "Invalid chunk size")
                            return None
                        if chunk_size < 0:
                            self._send_err(400, "ADAPTER_BAD_CHUNKED_REQUEST", "Negative chunk size")
                            return None
                        if chunk_size == 0:
                            while True:
                                trailer = self.rfile.readline(4096)
                                if not trailer or trailer in (b"\r\n", b"\n"):
                                    break
                            break
                        if len(buf) + chunk_size > outer.max_request_bytes:
                            self._send_err(413, "ADAPTER_REQUEST_TOO_LARGE", "Request exceeds adapter byte limit")
                            return None
                        chunk = self.rfile.read(chunk_size)
                        if len(chunk) != chunk_size:
                            self._send_err(400, "ADAPTER_TRUNCATED_REQUEST", "Truncated chunked request body")
                            return None
                        buf.extend(chunk)
                        if self.rfile.readline(4) not in (b"\r\n", b"\n"):
                            self._send_err(400, "ADAPTER_BAD_CHUNKED_REQUEST", "Missing CRLF after chunk")
                            return None
                    return bytes(buf)

                cl_headers = self.headers.get_all("Content-Length") or []
                if len(cl_headers) > 1:
                    self._send_err(400, "ADAPTER_BAD_CONTENT_LENGTH", "Duplicate Content-Length headers")
                    return None
                if len(cl_headers) == 0:
                    return b""
                try:
                    n = int(cl_headers[0])
                except ValueError:
                    self._send_err(400, "ADAPTER_BAD_CONTENT_LENGTH", "Invalid Content-Length")
                    return None
                if n < 0 or n > outer.max_request_bytes:
                    self._send_err(413, "ADAPTER_REQUEST_TOO_LARGE", "Request exceeds adapter byte limit")
                    return None
                body = self.rfile.read(n) if n > 0 else b""
                if len(body) != n:
                    self._send_err(400, "ADAPTER_TRUNCATED_REQUEST", "Truncated request body")
                    return None
                return body

            def _forward(self) -> None:
                if self.command == "CONNECT":
                    self._send_err(405, "ADAPTER_CONNECT_FORBIDDEN", "CONNECT method is forbidden")
                    return
                if "://" in self.path:
                    self._send_err(403, "ADAPTER_ABSOLUTE_URI_FORBIDDEN", "Absolute URI request target is forbidden")
                    return
                body = self._read_bounded_body()
                if body is None:
                    return
                fwd_headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower()
                    not in {"connection", "proxy-connection", "keep-alive", "transfer-encoding", "content-length"}
                }
                if body or self.headers.get("Content-Length") is not None or self.headers.get("Transfer-Encoding") is not None:
                    fwd_headers["Content-Length"] = str(len(body))
                fwd_headers["Connection"] = "close"

                conn = _UnixHTTPConnection(str(outer.socket_path), timeout=outer.uds_timeout_sec)
                try:
                    conn.request(self.command, self.path, body=body, headers=fwd_headers)
                    resp = conn.getresponse()
                    status = int(resp.status)
                    ct = resp.getheader("Content-Type") or "application/json"
                    resp_body = resp.read(outer.max_response_bytes + 1)
                except (OSError, http.client.HTTPException) as exc:
                    self._send_err(502, "ADAPTER_PROXY_UNAVAILABLE", f"Proxy UDS unavailable: {exc}")
                    return
                finally:
                    conn.close()

                if len(resp_body) > outer.max_response_bytes:
                    self._send_err(502, "ADAPTER_RESPONSE_TOO_LARGE", "Proxy response exceeded adapter limit")
                    return

                with outer._lock:
                    outer.forwarded_requests += 1
                    if status == 200:
                        outer.successful_requests += 1

                self.send_response(status)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(resp_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if resp_body:
                    self.wfile.write(resp_body)
                self.wfile.flush()

            def do_POST(self) -> None:
                self._forward()

            def do_GET(self) -> None:
                self._forward()

            def do_PUT(self) -> None:
                self._forward()

            def do_DELETE(self) -> None:
                self._forward()

            def do_CONNECT(self) -> None:
                self._forward()

        self._server = HTTPServer((self.host, self.requested_port), _BridgeHandler)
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
