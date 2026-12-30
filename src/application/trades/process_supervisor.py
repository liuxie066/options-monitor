from __future__ import annotations

import contextlib
import multiprocessing
import os
from pathlib import Path
import signal
import subprocess
import sys
from collections.abc import Sequence


_REPO_ROOT = str(Path(__file__).resolve().parents[3])
_ORIGINAL_MP_GET_CONTEXT = multiprocessing.get_context
_SIGTERM_EXIT_CODE = 128 + int(signal.SIGTERM)


def _coerce_exit_code(value: object) -> int:
    try:
        code = int(value)
    except (TypeError, ValueError):
        return 1
    return code if 0 <= code <= 255 else 1


def hard_exit(code: int) -> None:
    """Exit the isolated listener child without waiting for SDK-owned threads."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(_coerce_exit_code(code))


def _trade_intake_child(argv: Sequence[str]) -> None:
    code = 1
    try:
        from src.application.trades import auto_intake

        token = auto_intake._SUPERVISED_SIGTERM_EXIT_CODE.set(_SIGTERM_EXIT_CODE)
        try:
            code = _coerce_exit_code(auto_intake.main(list(argv)))
        finally:
            auto_intake._SUPERVISED_SIGTERM_EXIT_CODE.reset(token)
    except SystemExit as exc:
        code = _coerce_exit_code(exc.code)
    except BaseException as exc:
        print(
            f"[ERROR] trade-intake child crashed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        code = 1
    hard_exit(code)


_ORIGINAL_CHILD = _trade_intake_child


def _parent_exit_code(child_exit_code: int | None) -> int:
    if child_exit_code is None:
        return 1
    if child_exit_code < 0:
        return min(128 + abs(child_exit_code), 255)
    return _coerce_exit_code(child_exit_code)


def _supervisor_exit_code(
    child_exit_code: int | None,
    *,
    sigterm_received: bool,
) -> int:
    if sigterm_received and child_exit_code in (0, -signal.SIGTERM, _SIGTERM_EXIT_CODE):
        return 0
    return _parent_exit_code(child_exit_code)


def _child_command(argv: Sequence[str]) -> list[str]:
    flags = ["-BS"] if sys.flags.no_site else ["-B"]
    return [
        sys.executable,
        *flags,
        "-m",
        "src.application.trades.process_supervisor",
        "--child",
        *list(argv),
    ]


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH") or ""
    entries = [part for part in existing.split(os.pathsep) if part]
    if _REPO_ROOT not in entries:
        env["PYTHONPATH"] = os.pathsep.join([_REPO_ROOT, *entries]) if entries else _REPO_ROOT
    return env


class _SupervisorSignalStop(BaseException):
    """Raised from SIGTERM handler to trigger bounded child shutdown."""


def _run_subprocess_trade_intake(argv: Sequence[str]) -> int:
    child: subprocess.Popen[bytes] | None = None
    previous_sigterm = None
    installed_sigterm = False
    sigterm_received = False
    defer_sigterm_raise = False
    stopping_child = False

    def _stop_child() -> None:
        nonlocal stopping_child
        stopping_child = True
        if child is not None and child.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    child.kill()
                child.wait()

    def _handle_sigterm(_signum: int, _frame: object) -> None:
        nonlocal sigterm_received
        sigterm_received = True
        if not stopping_child and not defer_sigterm_raise:
            raise _SupervisorSignalStop()

    try:
        previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        installed_sigterm = True
    except ValueError:
        # Not on the main thread.
        pass

    try:
        defer_sigterm_raise = True
        try:
            child = subprocess.Popen(_child_command(argv), env=_subprocess_env())
        finally:
            defer_sigterm_raise = False
        if sigterm_received:
            _stop_child()
        else:
            while True:
                try:
                    child.wait()
                    break
                except KeyboardInterrupt:
                    _stop_child()
                    return 0
                except _SupervisorSignalStop:
                    _stop_child()
                    break
    except _SupervisorSignalStop:
        if child is None:
            return 0
        _stop_child()
    finally:
        if installed_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)
        if child is not None and child.poll() is None:
            _stop_child()
    return _supervisor_exit_code(
        child.returncode if child is not None else None,
        sigterm_received=sigterm_received,
    )


def run_trade_intake_process(argv: Sequence[str]) -> int:
    """Run trade intake in a disposable child and propagate its exit status."""
    if (
        multiprocessing.get_context is _ORIGINAL_MP_GET_CONTEXT
        and _trade_intake_child is _ORIGINAL_CHILD
    ):
        return _run_subprocess_trade_intake(argv)
    context = multiprocessing.get_context("spawn")
    child = context.Process(
        target=_trade_intake_child,
        args=(list(argv),),
        name="options-monitor-trade-intake",
    )
    child.start()
    try:
        child.join()
    except KeyboardInterrupt:
        if child.is_alive():
            child.terminate()
        child.join(timeout=5)
        if child.is_alive():
            child.kill()
            child.join()
        return 0
    return _parent_exit_code(child.exitcode)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        _trade_intake_child(sys.argv[2:])
    raise SystemExit("usage: process_supervisor --child [argv...]")
