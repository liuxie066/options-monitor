"""Standard-library sandbox entry: isolated homes, byte-transparent HTTP/UDS bridge."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import select
import signal
import socket
import socketserver
import subprocess
import threading


class _Bridge(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Relay(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
                upstream.settimeout(3.0)
                self.request.settimeout(3.0)
                upstream.connect(self.server.uds_path)
                readable = [self.request, upstream]
                while readable and not self.server.stopping.is_set():
                    ready, _, _ = select.select(readable, [], [], 0.2)
                    # Read responses first if the proxy has already rejected the request.
                    for source in sorted(ready, key=lambda peer: peer is not upstream):
                        try:
                            data = source.recv(65536)
                        except (ConnectionResetError, BrokenPipeError):
                            data = b""
                        target = upstream if source is self.request else self.request
                        if data:
                            try:
                                target.sendall(data)
                                continue
                            except OSError:
                                if source is upstream:
                                    return
                                # The proxy may close its read side after sending an HTTP error.
                                # Stop uploading, but still drain that response to the client.
                        readable.remove(source)
                        try:
                            target.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        if source is upstream:
                            return
        except OSError:
            return


def run_worker(*, input_dir: Path, out_dir: Path, scratch_dir: Path, socket_path: Path,
               loopback_port: int = 18443) -> int:
    runtime = json.loads((input_dir / "runtime.json").read_bytes())
    temporary = scratch_dir / "result.json"
    # Validate argv before acquiring a listening socket or starting a thread.
    argv = list(runtime["codex_argv"])
    argv[argv.index("--output-schema") + 1] = str(input_dir / "result.schema.json")
    argv[argv.index("--output-last-message") + 1] = str(temporary)
    request_path = input_dir / "request.json"
    for name in ("home", "codex", "tmp"):
        (scratch_dir / name).mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {
        "HOME": str(scratch_dir / "home"), "CODEX_HOME": str(scratch_dir / "codex"),
        "CODEX_SQLITE_HOME": str(scratch_dir / "codex"), "TMPDIR": str(scratch_dir / "tmp"),
        "PATH": "/usr/local/bin:/usr/bin:/bin", "OPENAI_API_KEY": runtime["dummy_client_token"],
    }
    for key in ("SSL_CERT_FILE", "CODEX_CA_CERTIFICATE"):
        if key in os.environ:
            env[key] = os.environ[key]
    child: subprocess.Popen | None = None
    bridge = None
    thread = None
    terminated = False
    exit_code = 128 + signal.SIGTERM

    def stop_worker(_signum, _frame):
        nonlocal terminated
        # Never throw from a handler: that could interrupt a finally block itself.
        terminated = True

    install_handler = threading.current_thread() is threading.main_thread()
    previous_handler = signal.signal(signal.SIGTERM, stop_worker) if install_handler else None
    try:
        # Bind atomically; try every allowed port rather than probing then racing another task.
        for port in (loopback_port, *(p for p in range(18440, 18448) if p != loopback_port)):
            try:
                bridge = _Bridge(("127.0.0.1", port), _Relay)
                break
            except OSError as exc:
                import errno
                if exc.errno != errno.EADDRINUSE:
                    raise
        if bridge is None:
            raise OSError("All analysis bridge ports are occupied")
        bridge.uds_path = str(socket_path)
        bridge.stopping = threading.Event()
        env["OPENAI_BASE_URL"] = f"http://127.0.0.1:{bridge.server_address[1]}/v1"
        thread = threading.Thread(target=bridge.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        if not terminated:
            with request_path.open("rb") as request_stream:
                child = subprocess.Popen(argv, stdin=request_stream, env=env, cwd=scratch_dir,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while not terminated:
                try:
                    child.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if not terminated:
                if child.returncode == 0:
                    if temporary.is_symlink() or not temporary.is_file():
                        raise ValueError("Codex did not write a regular result")
                    # scratch and out may be different filesystems; publish atomically on out.
                    staged = out_dir / ".result.json.pending"
                    try:
                        with staged.open("xb") as output:
                            output.write(temporary.read_bytes())
                            output.flush()
                            os.fsync(output.fileno())
                        os.replace(staged, out_dir / "result.json")
                    finally:
                        staged.unlink(missing_ok=True)
                exit_code = child.returncode if child.returncode >= 0 else 128 + abs(child.returncode)
    finally:
        try:
            if child is not None:
                if child.poll() is None:
                    child.terminate()
                try:
                    child.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        finally:
            try:
                if bridge is not None:
                    bridge.stopping.set()
                    if thread is not None and thread.is_alive():
                        bridge.shutdown()
                    bridge.server_close()
                    if thread is not None and thread.ident is not None:
                        thread.join()
            finally:
                if install_handler:
                    signal.signal(signal.SIGTERM, previous_handler)
    return 128 + signal.SIGTERM if terminated else exit_code



def main() -> int:
    parser = argparse.ArgumentParser()
    for name in ("input-dir", "out-dir", "scratch-dir", "socket"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--loopback-port", type=int, choices=range(18440, 18448), default=18443)
    args = parser.parse_args()
    return run_worker(input_dir=args.input_dir, out_dir=args.out_dir, scratch_dir=args.scratch_dir,
                      socket_path=args.socket, loopback_port=args.loopback_port)


if __name__ == "__main__":
    raise SystemExit(main())
