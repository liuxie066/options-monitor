"""Stage 1b-0 minimal Mode B adapter (private loopback HTTP -> UDS bridge + stdin-only CLI runner).

Scope boundary (Design v2 §4.1 & §4.3 Mode B):
- Bridges strictly ``127.0.0.1:<port>`` HTTP requests to the single-run ``/model.sock`` UDS.
- Feeds verified task input to the CLI child via anonymous stdin pipe (NEVER via argv).
- Strips inherited host environment variables and injects ONLY:
  ``HOME=<out>/home``, ``TMPDIR=<out>/tmp``, ``OPENAI_BASE_URL=http://127.0.0.1:<port>/v1``,
  ``OPENAI_API_KEY=dummy`` (plus optional explicit safe PATH for offline harness execution).
- Reads the output file once without following symlinks (1..65536 bytes), validates strict
  ``om.analysis.result.v1`` schema and egress safety, and audits before/after files under
  ``HOME`` / ``TMPDIR`` / output directory to detect leftover session/history/auth artifacts.
- Does NOT claim Linux systemd/PrivateNetwork/RootDirectory isolation on non-Linux hosts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import threading
import time
from typing import Any

from src.application.analysis.contracts import AnalysisExportError
from src.application.analysis.trial_1b0.fake_proxy import TrialAuthProxyServer
from src.application.analysis.trial_1b0.sandbox_spec import (
    DUMMY_API_KEY_PLACEHOLDER,
    Trial1b0Error,
    parse_and_validate_result_v1_bytes,
)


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
    """Private 127.0.0.1 HTTP -> single-run UDS forwarder for Mode B."""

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
                        size_str = size_line.split(b";", 1)[0].strip()
                        try:
                            chunk_size = int(size_str, 16)
                        except ValueError:
                            self._send_err(400, "ADAPTER_BAD_CHUNKED_REQUEST", "Invalid chunk size")
                            return None
                        if chunk_size < 0:
                            self._send_err(400, "ADAPTER_BAD_CHUNKED_REQUEST", "Negative chunk size")
                            return None
                        if chunk_size == 0:
                            trailer_lines = 0
                            while True:
                                trailer = self.rfile.readline(4096)
                                if not trailer or trailer in (b"\r\n", b"\n"):
                                    break
                                trailer_lines += 1
                                if trailer_lines > 64:
                                    self._send_err(400, "ADAPTER_BAD_CHUNKED_REQUEST", "Too many chunked trailers")
                                    return None
                            break
                        if len(buf) + chunk_size > outer.max_request_bytes:
                            self._send_err(413, "ADAPTER_REQUEST_TOO_LARGE", "Request exceeds adapter byte limit")
                            return None
                        chunk = self.rfile.read(chunk_size)
                        if len(chunk) != chunk_size:
                            self._send_err(400, "ADAPTER_TRUNCATED_REQUEST", "Truncated chunked request body")
                            return None
                        buf.extend(chunk)
                        crlf = self.rfile.readline(4)
                        if crlf not in (b"\r\n", b"\n"):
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


def _read_regular_file_no_symlink(path: Path, *, max_bytes: int, label: str) -> bytes:
    """Read a regular file once without following symlinks (O_NOFOLLOW)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise Trial1b0Error("ADAPTER_UNSAFE_FILE", f"Cannot safely open {label}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Trial1b0Error("ADAPTER_NON_REGULAR_FILE", f"{label} is not a regular file")
        if st.st_size < 1 or st.st_size > max_bytes:
            raise Trial1b0Error(
                "ADAPTER_FILE_SIZE_OUT_OF_RANGE",
                f"{label} size {st.st_size} out of bounds (1..{max_bytes})",
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise Trial1b0Error("ADAPTER_FILE_SIZE_OUT_OF_RANGE", f"{label} exceeded {max_bytes} bytes during read")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _snapshot_tree_files(root: Path) -> set[str]:
    if not root.exists():
        return set()
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        rel_dir = dp.relative_to(root)
        for dname in dirnames:
            rel = str((rel_dir / dname).as_posix()) if rel_dir != Path(".") else dname
            found.add(f"{rel}/")
        for name in filenames:
            rel = str((rel_dir / name).as_posix()) if rel_dir != Path(".") else name
            found.add(rel)
    return found


@dataclass(frozen=True)
class AdapterTrialOutcome:
    """Structured offline execution outcome of the Stage 1b-0 Mode B adapter trial."""

    ok: bool
    reason_code: str
    child_exit_code: int | None
    timed_out: bool
    result_payload: dict[str, Any] | None
    result_sha256: str | None
    result_bytes: int
    unexpected_new_files: tuple[str, ...]
    bridge_forwarded_requests: int
    bridge_rejected_requests: int
    elapsed_sec: float


def run_mode_b_adapter_trial(
    *,
    input_path: Path,
    output_path: Path,
    socket_path: Path,
    child_argv: Sequence[str],
    trial_proxy: TrialAuthProxyServer | None = None,
    work_dir: Path | None = None,
    timeout_sec: float = 15.0,
    kill_grace_sec: float = 1.0,
    loopback_port: int = 0,
    expected_run_id: str | None = None,
    expected_kind: str | None = None,
    expected_scope: Mapping[str, Any] | None = None,
    expected_snapshot_sha256: str | None = None,
    real_account_labels: Sequence[str] = (),
    extra_clean_env: Mapping[str, str] | None = None,
    max_input_bytes: int = 262144,
    max_result_bytes: int = 65536,
) -> AdapterTrialOutcome:
    """Execute one offline Mode B trial: loopback HTTP -> UDS proxy with clean env & stdin pipe.

    Notes:
    - Input bytes are fed to the child via stdin pipe ONLY (never placed in argv).
    - Inherited host environment variables are completely cleared; child sees only
      HOME, TMPDIR, OPENAI_BASE_URL, OPENAI_API_KEY=dummy, and optional explicit safe entries.
    - Any unexpected file left behind in HOME, TMPDIR, or output parent (other than output_path)
      is reported in ``unexpected_new_files`` and fails the clean-workspace check.
    """
    started = time.monotonic()
    input_bytes = _read_regular_file_no_symlink(Path(input_path), max_bytes=max_input_bytes, label="input")

    out_path = Path(output_path)
    out_dir = out_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    if out_dir.is_symlink() or any(out_dir.iterdir()):
        raise Trial1b0Error("ADAPTER_OUTPUT_NOT_EMPTY", "Trial requires a fresh output directory")
    # Only a new, single-use fake proxy can attest to this JSON stub run.
    fresh_proxy = (
        trial_proxy is not None and trial_proxy.socket_path == socket_path
        and not trial_proxy.audit_events and trial_proxy.run_auth.request_count == 0
    )
    home_dir = out_dir / "home"
    tmp_dir = out_dir / "tmp"
    home_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    before_files = _snapshot_tree_files(out_dir)

    bridge = LoopbackToUdsBridge(socket_path=Path(socket_path), port=loopback_port)
    host, bound_port = bridge.start()

    child_env: dict[str, str] = {
        "HOME": str(home_dir),
        "TMPDIR": str(tmp_dir),
        "OPENAI_BASE_URL": f"http://{host}:{bound_port}/v1",
        "OPENAI_API_KEY": DUMMY_API_KEY_PLACEHOLDER,
    }
    if extra_clean_env:
        for k, v in extra_clean_env.items():
            if k in {"HOME", "TMPDIR", "OPENAI_BASE_URL", "OPENAI_API_KEY"}:
                raise Trial1b0Error("ADAPTER_ENV_OVERRIDE_FORBIDDEN", f"Cannot override reserved env var {k}")
            child_env[str(k)] = str(v)

    timed_out = False
    exit_code: int | None = None
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            list(child_argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(work_dir or out_dir),
            env=child_env,
            start_new_session=True,
        )
        try:
            proc.communicate(input=input_bytes, timeout=timeout_sec)
            exit_code = int(proc.returncode)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=kill_grace_sec)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=2.0)
            exit_code = proc.returncode
    finally:
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=kill_grace_sec)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=2.0)
        bridge.stop()

    after_files = _snapshot_tree_files(out_dir)
    expected_out_rel = out_path.name
    unexpected = tuple(sorted(f for f in (after_files - before_files) if f != expected_out_rel))
    elapsed = time.monotonic() - started

    if timed_out:
        return AdapterTrialOutcome(
            ok=False,
            reason_code="ADAPTER_CHILD_TIMEOUT",
            child_exit_code=exit_code,
            timed_out=True,
            result_payload=None,
            result_sha256=None,
            result_bytes=0,
            unexpected_new_files=unexpected,
            bridge_forwarded_requests=bridge.forwarded_requests,
            bridge_rejected_requests=bridge.rejected_requests,
            elapsed_sec=elapsed,
        )

    if exit_code != 0:
        return AdapterTrialOutcome(
            ok=False,
            reason_code="ADAPTER_CHILD_NONZERO_EXIT",
            child_exit_code=exit_code,
            timed_out=False,
            result_payload=None,
            result_sha256=None,
            result_bytes=0,
            unexpected_new_files=unexpected,
            bridge_forwarded_requests=bridge.forwarded_requests,
            bridge_rejected_requests=bridge.rejected_requests,
            elapsed_sec=elapsed,
        )

    if unexpected:
        return AdapterTrialOutcome(
            ok=False,
            reason_code="ADAPTER_UNEXPECTED_FILES_WRITTEN",
            child_exit_code=exit_code,
            timed_out=False,
            result_payload=None,
            result_sha256=None,
            result_bytes=0,
            unexpected_new_files=unexpected,
            bridge_forwarded_requests=bridge.forwarded_requests,
            bridge_rejected_requests=bridge.rejected_requests,
            elapsed_sec=elapsed,
        )

    try:
        raw_result = _read_regular_file_no_symlink(out_path, max_bytes=max_result_bytes, label="result")
        result_sha = hashlib.sha256(raw_result).hexdigest()
        validated = parse_and_validate_result_v1_bytes(
            raw_result,
            max_bytes=max_result_bytes,
            expected_run_id=expected_run_id,
            expected_kind=expected_kind,
            expected_scope=expected_scope,
            expected_snapshot_sha256=expected_snapshot_sha256,
            real_account_labels=real_account_labels,
        )
        if (
            not fresh_proxy or trial_proxy is None
            or bridge.forwarded_requests != 1 or bridge.successful_requests != 1 or bridge.rejected_requests
            or trial_proxy.run_auth.request_count != 1 or trial_proxy.run_auth.upstream_forwarded_count != 1
            or trial_proxy.run_auth.run_id != validated["run_id"]
            or trial_proxy.run_auth.expected_input_sha256 != hashlib.sha256(input_bytes).hexdigest()
            or len(trial_proxy.audit_events) != 1
            or trial_proxy.audit_events[0].outcome != "allowed"
            or trial_proxy.audit_events[0].result_sha256 != result_sha
        ):
            raise Trial1b0Error("ADAPTER_UNVERIFIED_EXCHANGE", "Result lacks a matching successful JSON exchange")
    except (Trial1b0Error, AnalysisExportError) as exc:
        return AdapterTrialOutcome(
            ok=False,
            reason_code=exc.code,
            child_exit_code=exit_code,
            timed_out=False,
            result_payload=None,
            result_sha256=None,
            result_bytes=0,
            unexpected_new_files=unexpected,
            bridge_forwarded_requests=bridge.forwarded_requests,
            bridge_rejected_requests=bridge.rejected_requests,
            elapsed_sec=elapsed,
        )

    return AdapterTrialOutcome(
        ok=True,
        reason_code="OK",
        child_exit_code=exit_code,
        timed_out=False,
        result_payload=validated,
        result_sha256=result_sha,
        result_bytes=len(raw_result),
        unexpected_new_files=unexpected,
        bridge_forwarded_requests=bridge.forwarded_requests,
        bridge_rejected_requests=bridge.rejected_requests,
        elapsed_sec=elapsed,
    )
