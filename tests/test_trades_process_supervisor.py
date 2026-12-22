from __future__ import annotations

import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from src.application.trades import process_supervisor


def test_hard_exit_does_not_wait_for_non_daemon_threads() -> None:
    script = """
import threading
import time
from src.application.trades.process_supervisor import hard_exit
threading.Thread(target=lambda: time.sleep(60), daemon=False).start()
hard_exit(78)
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        timeout=5,
    )
    assert completed.returncode == 78


def test_parent_exit_code_preserves_application_status() -> None:
    assert process_supervisor._parent_exit_code(0) == 0
    assert process_supervisor._parent_exit_code(1) == 1
    assert process_supervisor._parent_exit_code(78) == 78


def test_parent_exit_code_maps_signal_and_missing_status_to_failure() -> None:
    assert process_supervisor._parent_exit_code(-15) == 143
    assert process_supervisor._parent_exit_code(None) == 1


def test_child_entry_hard_exits_with_application_status(monkeypatch) -> None:
    import src.application.trades.auto_intake as auto_intake

    observed: list[int] = []
    monkeypatch.setattr(auto_intake, "main", lambda argv: 78)
    monkeypatch.setattr(process_supervisor, "hard_exit", lambda code: observed.append(code))

    process_supervisor._trade_intake_child(["--config", "config.us.json"])

    assert observed == [78]


@pytest.mark.parametrize("source_code", [1, 78])
def test_child_entry_preserves_real_coordinator_result(monkeypatch, source_code) -> None:
    from src.application.trades import auto_intake

    observed = []

    def run_main(argv):
        assert argv == ["--runtime-root", "/isolated-fixture"]
        return auto_intake._coordinate_listener_sources(
            [{"id": "result"}, {"id": "clean"}],
            run_source=lambda source, _stop: source_code if source["id"] == "result" else 0,
        )

    monkeypatch.setattr(auto_intake, "main", run_main)
    monkeypatch.setattr(process_supervisor, "hard_exit", observed.append)
    process_supervisor._trade_intake_child(["--runtime-root", "/isolated-fixture"])
    assert observed == [source_code]


def test_supervisor_terminates_child_on_keyboard_interrupt(monkeypatch) -> None:
    events: list[object] = []

    class _FakeChild:
        exitcode = None

        def start(self) -> None:
            events.append("start")

        def join(self, timeout=None) -> None:
            events.append(("join", timeout))
            if timeout is None and events.count(("join", None)) == 1:
                raise KeyboardInterrupt

        def is_alive(self) -> bool:
            return "terminate" not in events

        def terminate(self) -> None:
            events.append("terminate")

        def kill(self) -> None:
            events.append("kill")

    fake_child = _FakeChild()
    fake_context = SimpleNamespace(
        Process=lambda **kwargs: events.append(("process", kwargs)) or fake_child
    )
    monkeypatch.setattr(process_supervisor.multiprocessing, "get_context", lambda method: fake_context)

    assert process_supervisor.run_trade_intake_process(["--config", "config.us.json"]) == 0
    assert events[0][0] == "process"
    assert events[0][1]["target"] is process_supervisor._trade_intake_child
    assert events[0][1]["args"] == (["--config", "config.us.json"],)
    assert "terminate" in events
    assert "kill" not in events


def test_subprocess_supervisor_runs_without_resource_tracker_and_propagates_exit_code() -> None:
    script = """
import os, subprocess
from src.application.trades import process_supervisor

rc = process_supervisor.run_trade_intake_process(["--help"])
assert rc == 0, rc
out = subprocess.check_output(["ps", "-eo", "pid=,ppid=,args="], text=True)
me = os.getpid()
children = [
    (int(parts[0]), parts[2])
    for line in out.splitlines()
    for parts in [line.strip().split(None, 2)]
    if len(parts) == 3 and int(parts[1]) == me and "ps -eo" not in parts[2]
]
assert not children, children
"""
    completed = subprocess.run(
        [sys.executable, "-B", "-c", script],
        check=False,
        timeout=15,
    )
    assert completed.returncode == 0, completed


def test_subprocess_supervisor_forwards_sigterm_to_child(tmp_path) -> None:
    pid_file = tmp_path / "child.pid"
    script = f"""
import signal, sys, time
from pathlib import Path
from src.application.trades import process_supervisor

child_code = '''
import os, signal, time
from pathlib import Path
Path({str(pid_file)!r}).write_text(str(os.getpid()))
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
time.sleep(30)
'''
process_supervisor._child_command = lambda _argv: [sys.executable, "-B", "-c", child_code]
raise SystemExit(process_supervisor.run_trade_intake_process([]))
"""
    proc = subprocess.Popen([sys.executable, "-B", "-c", script])
    try:
        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists()
        proc.terminate()
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_subprocess_supervisor_escalates_sigkill_when_child_ignores_sigterm(tmp_path) -> None:
    pid_file = tmp_path / "stubborn_child.pid"
    script = f"""
import signal, sys, time
from pathlib import Path
from src.application.trades import process_supervisor

child_code = '''
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path({str(pid_file)!r}).write_text(str(os.getpid()))
time.sleep(30)
'''
process_supervisor._child_command = lambda _argv: [sys.executable, "-B", "-c", child_code]
raise SystemExit(process_supervisor.run_trade_intake_process([]))
"""
    proc = subprocess.Popen([sys.executable, "-B", "-c", script])
    try:
        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists()
        proc.terminate()
        # 5s grace + kill should finish well within 10s
        rc = proc.wait(timeout=10)
        assert rc == 137  # 128 + SIGKILL(9)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
