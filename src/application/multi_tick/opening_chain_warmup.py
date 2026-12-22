"""Lightweight supervisor for pre-opening option-chain warmup.

Kept free of pandas and formal-scan modules so a supervisor process does not
retain formal scan imports alongside the spawned warmup worker. Uses
``subprocess.Popen`` on the unpatched production path so Python's permanent
``multiprocessing.resource_tracker`` helper process is not left behind.
"""
from __future__ import annotations

from datetime import datetime, timezone
import importlib
import json
import multiprocessing
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable

from src.infrastructure.fetch_control import (
    SUPERVISED_SUBPROCESS_PARENT_ENV,
    check_fetch_control,
)


_REPO_ROOT = str(Path(__file__).resolve().parents[3])
_ORIGINAL_MP_GET_CONTEXT = multiprocessing.get_context


def _opening_chain_warmup_summary(
    *,
    next_formal_target_utc: str,
    worker_stop_at_utc: str,
    lock_release_by_utc: str,
) -> dict[str, Any]:
    return {
        "status": "not_applicable",
        "next_formal_target_utc": next_formal_target_utc,
        "worker_stop_at_utc": worker_stop_at_utc,
        "lock_release_by_utc": lock_release_by_utc,
        "planned_shards": 0,
        "cache_hit_shards": 0,
        "fetched_shards": 0,
        "failed_shards": 0,
        "deadline_skipped_shards": 0,
        "planned_symbols": 0,
        "completed_symbols": 0,
        "option_chain_opend_calls": 0,
        "option_chain_rate_gate_wait_ms": 0,
        "option_contract_snapshot_requested_codes": 0,
        "child_terminated": False,
        "duration_ms": 0,
        "reason_codes": [],
    }


def _warm_required_data_chain_cache_child(
    send_conn: Any,
    kwargs: dict[str, Any],
) -> None:
    prefetch = importlib.import_module("src.application.multi_tick.required_data_prefetch")
    prefetch._warm_required_data_chain_cache_child(send_conn, kwargs)


_DEFAULT_CHILD_TARGET = _warm_required_data_chain_cache_child


def _child_command(progress_fd: int) -> list[str]:
    flags = ["-BS"] if sys.flags.no_site else ["-B"]
    return [
        sys.executable,
        *flags,
        "-m",
        "src.application.multi_tick.opening_chain_warmup",
        "--progress-fd",
        str(progress_fd),
    ]


_REQUEST_FD_ENV = "OM_OPENING_CHAIN_WARMUP_REQUEST_FD"


def _subprocess_env(*, request_fd: int | None = None) -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH") or ""
    entries = [part for part in existing.split(os.pathsep) if part]
    if _REPO_ROOT not in entries:
        env["PYTHONPATH"] = os.pathsep.join([_REPO_ROOT, *entries]) if entries else _REPO_ROOT
    env[SUPERVISED_SUBPROCESS_PARENT_ENV] = str(os.getpid())
    if request_fd is not None:
        env[_REQUEST_FD_ENV] = str(request_fd)
    else:
        env.pop(_REQUEST_FD_ENV, None)
    return env


def _use_subprocess_worker() -> bool:
    if _warm_required_data_chain_cache_child is not _DEFAULT_CHILD_TARGET:
        return False
    if multiprocessing.get_context is not _ORIGINAL_MP_GET_CONTEXT:
        return False
    prefetch = sys.modules.get("src.application.multi_tick.required_data_prefetch")
    if prefetch is not None:
        if getattr(prefetch, "_warm_required_data_chain_cache_child", None) is not getattr(
            prefetch, "_ORIGINAL_WARM_CHILD", None
        ):
            return False
        if getattr(prefetch, "_warm_required_data_chain_cache_inprocess", None) is not getattr(
            prefetch, "_ORIGINAL_WARM_INPROCESS", None
        ):
            return False
    return True


def _resolve_child_target() -> Callable[[Any, dict[str, Any]], None]:
    if _warm_required_data_chain_cache_child is not _DEFAULT_CHILD_TARGET:
        return _warm_required_data_chain_cache_child
    prefetch = sys.modules.get("src.application.multi_tick.required_data_prefetch")
    if prefetch is not None:
        target = getattr(prefetch, "_warm_required_data_chain_cache_child", None)
        if target is not None:
            return target
    return _warm_required_data_chain_cache_child


class _PipeSendConn:
    """Line-delimited JSON envelope writer matching Pipe connection semantics."""

    def __init__(self, fd: int) -> None:
        self._stream = os.fdopen(fd, "wb", buffering=0)
        self._lock = threading.Lock()
        self._closed = False

    def send(self, obj: Any) -> None:
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        with self._lock:
            if self._closed:
                return
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                count = self._stream.write(view[written:])
                if not count:
                    raise BrokenPipeError("opening chain warm-up progress pipe closed")
                written += count

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stream.close()


def _run_subprocess_worker(progress_fd: int) -> None:
    request_fd_raw = os.environ.pop(_REQUEST_FD_ENV, None)
    if request_fd_raw is not None:
        with os.fdopen(int(request_fd_raw), "rb") as request_file:
            request_file.seek(0)
            request = json.loads(request_file.read().decode("utf-8"))
    else:
        raw = sys.stdin.buffer.readline()
        request = json.loads(raw.decode("utf-8"))
    wait_sec = max(0.0, float(request["wait_sec"]))
    kwargs: dict[str, Any] = {
        "base": Path(request["base"]),
        "base_cfg": dict(request["base_cfg"]),
        "cfg_path": Path(request["cfg_path"]),
        "accounts": list(request["accounts"]),
        "markets_to_run": list(request["markets_to_run"]),
        "symbols_arg": request["symbols_arg"],
        "next_formal_target_utc": str(request["next_formal_target_utc"]),
        "worker_stop_at_utc": str(request["worker_stop_at_utc"]),
        "lock_release_by_utc": str(request["lock_release_by_utc"]),
        "deadline": time.monotonic() + wait_sec,
    }
    if request.get("cancellable"):
        cancel_event = threading.Event()

        def watch_cancel() -> None:
            try:
                sys.stdin.buffer.read(1)
            except Exception:
                pass
            cancel_event.set()

        threading.Thread(target=watch_cancel, daemon=True).start()
        kwargs["cancelled"] = cancel_event.is_set
    conn = _PipeSendConn(progress_fd)
    _warm_required_data_chain_cache_child(conn, kwargs)


def _unfinished_shard_count(summary: dict[str, Any]) -> int:
    return max(
        0,
        int(summary.get("planned_shards") or 0)
        - int(summary.get("cache_hit_shards") or 0)
        - int(summary.get("fetched_shards") or 0)
        - int(summary.get("failed_shards") or 0)
        - int(summary.get("deadline_skipped_shards") or 0),
    )


def _finalize_unreceived_summary(
    summary: dict[str, Any], *, was_cancelled: bool, deadline_reached: bool,
) -> None:
    summary["status"] = "deadline_reached" if deadline_reached else "degraded"
    count_key = "deadline_skipped_shards" if deadline_reached else "failed_shards"
    summary[count_key] += _unfinished_shard_count(summary)
    reason = (
        "worker_cancelled"
        if was_cancelled
        else ("worker_deadline_reached" if deadline_reached else "child_failed")
    )
    reasons = list(summary.get("reason_codes") or [])
    if reason not in reasons:
        reasons.append(reason)
    summary["reason_codes"] = reasons[:8]


def _run_subprocess_supervisor(
    *,
    started: float,
    wait_sec: float,
    summary: dict[str, Any],
    request: dict[str, Any],
    cancelled: Callable[[], bool] | None,
) -> dict[str, Any]:
    encoded_request = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request_file = tempfile.TemporaryFile()
    progress_r: int | None = None
    progress_w: int | None = None
    try:
        request_file.write(encoded_request)
        request_file.flush()
        request_file.seek(0)
        request_fd = request_file.fileno()
        progress_r, progress_w = os.pipe()
        process = subprocess.Popen(
            _child_command(progress_w),
            stdin=subprocess.PIPE if cancelled is not None else subprocess.DEVNULL,
            pass_fds=(progress_w, request_fd),
            env=_subprocess_env(request_fd=request_fd),
        )
    except Exception as exc:
        request_file.close()
        for fd in (progress_r, progress_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        summary["status"] = "degraded"
        summary["reason_codes"] = [f"child_start_{type(exc).__name__.lower()}"]
        summary["duration_ms"] = max(0, int((time.monotonic() - started) * 1000))
        return summary
    except BaseException:
        request_file.close()
        for fd in (progress_r, progress_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        raise
    request_file.close()
    os.close(progress_w)

    stop_monotonic = started + wait_sec
    final_received = False
    pipe_closed = False
    was_cancelled = False
    child_survived_kill = False
    buffer = bytearray()

    def consume_pipe() -> None:
        nonlocal summary, final_received, pipe_closed
        try:
            chunk = os.read(progress_r, 65536)
        except OSError:
            pipe_closed = True
            return
        if not chunk:
            pipe_closed = True
            return
        buffer.extend(chunk)
        while True:
            newline = buffer.find(b"\n")
            if newline < 0:
                break
            raw_line = bytes(buffer[:newline])
            del buffer[: newline + 1]
            if not raw_line:
                continue
            try:
                envelope = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(envelope, dict) and isinstance(envelope.get("summary"), dict):
                summary = dict(envelope["summary"])
                final_received = bool(envelope.get("final"))

    selector: selectors.BaseSelector | None = None
    try:
        selector = selectors.DefaultSelector()
        selector.register(progress_r, selectors.EVENT_READ)
        while process.poll() is None and not final_received and not pipe_closed:
            if cancelled is not None and cancelled():
                was_cancelled = True
                if process.stdin is not None:
                    try:
                        process.stdin.close()
                    except OSError:
                        pass
                break
            remaining = stop_monotonic - time.monotonic()
            if remaining <= 0:
                break
            if selector.select(min(0.2, remaining)):
                consume_pipe()
        while not final_received and not pipe_closed and selector.select(0.0):
            consume_pipe()
    finally:
        try:
            if selector is not None:
                selector.close()
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except OSError:
                    pass
            deadline_reached = (
                not final_received
                and not pipe_closed
                and (was_cancelled or time.monotonic() >= stop_monotonic)
            )
            if final_received or pipe_closed or process.poll() is not None:
                try:
                    process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                    child_survived_kill = process.poll() is None
                summary["child_terminated"] = True
            if not final_received:
                _finalize_unreceived_summary(
                    summary, was_cancelled=was_cancelled, deadline_reached=deadline_reached,
                )
        finally:
            if process.poll() is None:
                try:
                    process.kill()
                    process.wait(timeout=1.0)
                except BaseException:
                    pass
            try:
                os.close(progress_r)
            except OSError:
                pass
    if child_survived_kill:
        raise RuntimeError("opening chain warm-up child survived kill")
    summary["duration_ms"] = max(0, int((time.monotonic() - started) * 1000))
    return summary


def warm_required_data_chain_cache(
    *,
    base: Path,
    base_cfg: dict[str, Any],
    cfg_path: Path,
    accounts: list[str],
    markets_to_run: list[str],
    symbols_arg: str | None,
    next_formal_target_utc: str,
    worker_stop_at_utc: str,
    lock_release_by_utc: str,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    check_fetch_control(deadline, cancelled)
    started = time.monotonic()
    summary = _opening_chain_warmup_summary(
        next_formal_target_utc=next_formal_target_utc,
        worker_stop_at_utc=worker_stop_at_utc,
        lock_release_by_utc=lock_release_by_utc,
    )
    try:
        stop_at = datetime.fromisoformat(worker_stop_at_utc.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        stop_at = None
    if stop_at is None or stop_at.tzinfo is None:
        summary["status"] = "degraded"
        summary["reason_codes"] = ["invalid_worker_deadline"]
        return summary
    wait_sec = max(0.0, (stop_at - datetime.now(timezone.utc)).total_seconds())
    if deadline is not None:
        wait_sec = min(wait_sec, max(0.0, deadline - started))
    if wait_sec <= 0:
        summary["status"] = "deadline_reached"
        summary["reason_codes"] = ["worker_deadline_reached"]
        return summary

    if _use_subprocess_worker():
        return _run_subprocess_supervisor(
            started=started,
            wait_sec=wait_sec,
            summary=summary,
            request={
                "base": str(Path(base)),
                "base_cfg": dict(base_cfg),
                "cfg_path": str(Path(cfg_path)),
                "accounts": list(accounts),
                "markets_to_run": list(markets_to_run),
                "symbols_arg": symbols_arg,
                "next_formal_target_utc": next_formal_target_utc,
                "worker_stop_at_utc": worker_stop_at_utc,
                "lock_release_by_utc": lock_release_by_utc,
                "wait_sec": wait_sec,
                "cancellable": cancelled is not None,
            },
            cancelled=cancelled,
        )

    ctx = multiprocessing.get_context("spawn")
    recv_conn, send_conn = ctx.Pipe(duplex=False)
    cancel_event = ctx.Event() if cancelled is not None else None
    child_controls: dict[str, Any] = {
        "deadline": min(started + wait_sec, deadline) if deadline is not None else started + wait_sec,
    }
    if cancel_event is not None:
        child_controls["cancelled"] = cancel_event.is_set
    process = ctx.Process(
        target=_resolve_child_target(),
        args=(
            send_conn,
            {
                "base": Path(base),
                "base_cfg": dict(base_cfg),
                "cfg_path": Path(cfg_path),
                "accounts": list(accounts),
                "markets_to_run": list(markets_to_run),
                "symbols_arg": symbols_arg,
                "next_formal_target_utc": next_formal_target_utc,
                "worker_stop_at_utc": worker_stop_at_utc,
                "lock_release_by_utc": lock_release_by_utc,
                **child_controls,
            },
        ),
        daemon=True,
    )
    stop_monotonic = started + wait_sec
    try:
        process.start()
    except Exception as exc:
        recv_conn.close()
        send_conn.close()
        summary["status"] = "degraded"
        summary["reason_codes"] = [f"child_start_{type(exc).__name__.lower()}"]
        summary["duration_ms"] = max(0, int((time.monotonic() - started) * 1000))
        return summary
    send_conn.close()
    final_received = False

    child_survived_kill = False
    pipe_closed = False

    def receive_summary() -> None:
        nonlocal summary, final_received, pipe_closed
        try:
            envelope = recv_conn.recv()
        except (EOFError, OSError):
            pipe_closed = True
            return
        if isinstance(envelope, dict) and isinstance(envelope.get("summary"), dict):
            summary = dict(envelope["summary"])
            final_received = bool(envelope.get("final"))

    was_cancelled = False
    try:
        while process.is_alive() and not final_received and not pipe_closed:
            if cancelled is not None and cancelled():
                was_cancelled = True
                assert cancel_event is not None
                cancel_event.set()
                break
            remaining = stop_monotonic - time.monotonic()
            if remaining <= 0:
                break
            if recv_conn.poll(min(0.2, remaining)):
                receive_summary()
        while not final_received and not pipe_closed and recv_conn.poll():
            receive_summary()
    except OSError:
        pipe_closed = True
    finally:
        # Final is sent after gateway cleanup and release of the prefetch lock.
        # EOF can precede process exit; neither it nor lingering SDK threads is
        # evidence that the worker exceeded its fetch deadline.
        deadline_reached = (
            not final_received
            and not pipe_closed
            and (was_cancelled or time.monotonic() >= stop_monotonic)
        )
        if final_received or pipe_closed or not process.is_alive():
            process.join(timeout=0.2)
        if process.is_alive():
            process.terminate()
            process.join(timeout=2.0)
            if process.is_alive():
                process.kill()
                process.join(timeout=2.0)
                child_survived_kill = process.is_alive()
            summary["child_terminated"] = True
        if not final_received:
            _finalize_unreceived_summary(
                summary, was_cancelled=was_cancelled, deadline_reached=deadline_reached,
            )
        recv_conn.close()
    if child_survived_kill:
        raise RuntimeError("opening chain warm-up child survived kill")
    summary["duration_ms"] = max(0, int((time.monotonic() - started) * 1000))
    return summary


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--progress-fd":
        raise SystemExit("usage: opening_chain_warmup --progress-fd <fd>")
    _run_subprocess_worker(int(sys.argv[2]))
