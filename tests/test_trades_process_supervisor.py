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


def test_supervisor_exit_code_distinguishes_ordered_sigterm_from_real_failures() -> None:
    assert process_supervisor._supervisor_exit_code(0, sigterm_received=True) == 0
    assert process_supervisor._supervisor_exit_code(-15, sigterm_received=True) == 0
    assert process_supervisor._supervisor_exit_code(143, sigterm_received=True) == 0
    assert process_supervisor._supervisor_exit_code(-9, sigterm_received=True) == 137
    assert process_supervisor._supervisor_exit_code(1, sigterm_received=True) == 1
    assert process_supervisor._supervisor_exit_code(78, sigterm_received=True) == 78
    assert process_supervisor._supervisor_exit_code(0, sigterm_received=False) == 0
    assert process_supervisor._supervisor_exit_code(-15, sigterm_received=False) == 143
    assert process_supervisor._supervisor_exit_code(143, sigterm_received=False) == 143
    assert process_supervisor._supervisor_exit_code(-9, sigterm_received=False) == 137
    assert process_supervisor._supervisor_exit_code(1, sigterm_received=False) == 1
    assert process_supervisor._supervisor_exit_code(78, sigterm_received=False) == 78
    assert process_supervisor._supervisor_exit_code(None, sigterm_received=False) == 1


@pytest.mark.parametrize(
    ("signal_target", "expected_rc"),
    [
        pytest.param("parent", 0, id="ordered-parent-sigterm"),
        pytest.param("child", 143, id="external-child-sigterm-fail-closed"),
    ],
)
def test_real_trade_intake_child_sigterm_distinguishes_parent_stop_from_external_child_kill(
    tmp_path, signal_target: str, expected_rc: int
) -> None:
    import json
    import os
    import signal

    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    data_config = runtime_root / "portfolio.runtime.json"
    data_config.write_text("{}", encoding="utf-8")
    status_path = runtime_root / "output_shared" / "state" / "trade_intake_status.json"
    close_marker = tmp_path / "listener_closed.txt"
    cfg_path = runtime_root / "config.us.json"
    cfg_path.write_text(
        json.dumps(
            {
                "market": "us",
                "accounts": ["lx"],
                "symbols": [{"symbol": "US.NVDA"}],
                "portfolio": {"data_config": str(data_config)},
                "notifications": {},
                "trade_intake": {
                    "enabled": True,
                    "mode": "dry-run",
                    "status_path": str(status_path),
                    "receipt": {"enabled": False},
                    "backfill": {"enabled": False},
                    "settlement_observation": {"enabled": False},
                    "account_mapping": {"1001": "lx"},
                    "futu_account_ids": ["1001"],
                },
            }
        ),
        encoding="utf-8",
    )
    child_harness = tmp_path / "real_child_harness.py"
    child_harness.write_text(
        f"""
from pathlib import Path
import sys
import threading
import time

from src.application.trades import auto_intake, process_supervisor
from src.adapters.futu import history_deals as futu_history_deals, trade_push as futu_trade_push


class _FakeTransportListener:
    def __init__(self, **_kwargs):
        self._closed = False

    def start(self, **_kwargs):
        # Simulate Futu SDK non-daemon background thread so hard_exit is exercised.
        threading.Thread(target=lambda: time.sleep(60), daemon=False).start()

    def check_health(self):
        return None

    def close(self):
        if not self._closed:
            self._closed = True
            Path({str(close_marker)!r}).write_text("closed", encoding="utf-8")


class _FakeHistoryClient:
    def __init__(self, **_kwargs):
        pass

    def close(self):
        return None


futu_trade_push.OpenDTradePushListener = _FakeTransportListener
futu_history_deals.OpenDHistoryDealClient = _FakeHistoryClient
process_supervisor._trade_intake_child(sys.argv[1:])
""",
        encoding="utf-8",
    )
    supervisor_script = f"""
import sys
from src.application.trades import process_supervisor

argv = [
    "--config", {str(cfg_path)!r},
    "--runtime-root", {str(runtime_root)!r},
    "--mode", "dry-run",
]
process_supervisor._child_command = lambda args: [
    sys.executable, "-B", {str(child_harness)!r}, *list(args),
]
raise SystemExit(process_supervisor.run_trade_intake_process(argv))
"""
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", supervisor_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        child_pid = None
        while time.monotonic() < deadline:
            if status_path.exists():
                try:
                    payload = json.loads(status_path.read_text(encoding="utf-8"))
                except ValueError:
                    payload = {}
                if payload.get("status") == "listening" and payload.get("pid"):
                    child_pid = int(payload["pid"])
                    break
            assert proc.poll() is None, proc.communicate()
            time.sleep(0.05)
        assert child_pid is not None, "real trade-intake child did not reach listening status"
        if signal_target == "parent":
            proc.terminate()
        else:
            os.kill(child_pid, signal.SIGTERM)
        rc = proc.wait(timeout=8)
        assert rc == expected_rc, proc.communicate()
        final_status = json.loads(status_path.read_text(encoding="utf-8"))
        assert final_status["status"] == "stopped"
        assert final_status["listener_connection_state"] == "stopped"
        assert close_marker.read_text(encoding="utf-8") == "closed"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_supervisor_popen_sigterm_window_reaps_child_and_never_leaves_orphan(tmp_path) -> None:
    child_pid_file = tmp_path / "spawned.pid"
    script = f"""
import os, signal, subprocess, sys
from pathlib import Path
from src.application.trades import process_supervisor

real_popen = subprocess.Popen

def injecting_popen(*args, **kwargs):
    proc = real_popen(*args, **kwargs)
    Path({str(child_pid_file)!r}).write_text(str(proc.pid), encoding="utf-8")
    os.kill(os.getpid(), signal.SIGTERM)
    return proc

process_supervisor.subprocess.Popen = injecting_popen
process_supervisor._child_command = lambda _argv: [sys.executable, "-B", "-c", "import time; time.sleep(30)"]
rc = process_supervisor.run_trade_intake_process([])
raise SystemExit(rc)
"""
    completed = subprocess.run([sys.executable, "-B", "-c", script], check=False, timeout=10)
    assert completed.returncode == 0
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    import os
    # Child must have been reaped; kill(pid, 0) must raise ProcessLookupError.
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_supervisor_popen_sigterm_window_preserves_exit_78() -> None:
    script = """
import os, signal, subprocess, sys
from src.application.trades import process_supervisor

real_popen = subprocess.Popen

def injecting_popen(*args, **kwargs):
    proc = real_popen(*args, **kwargs)
    proc.wait(timeout=5)
    os.kill(os.getpid(), signal.SIGTERM)
    return proc

process_supervisor.subprocess.Popen = injecting_popen
process_supervisor._child_command = lambda _argv: [sys.executable, "-B", "-c", "raise SystemExit(78)"]
raise SystemExit(process_supervisor.run_trade_intake_process([]))
"""
    completed = subprocess.run([sys.executable, "-B", "-c", script], check=False, timeout=10)
    assert completed.returncode == 78


def test_subprocess_supervisor_returns_zero_on_startup_sigterm_race(tmp_path) -> None:
    """When parent receives SIGTERM before child installs its handler, child exits -SIGTERM and parent returns 0."""
    pid_file = tmp_path / "child_dfl.pid"
    script = f"""
import sys
from src.application.trades import process_supervisor

child_code = '''
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_DFL)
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
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize(
    ("kill_signal", "expected_rc"),
    [
        pytest.param("SIGTERM", 143, id="external-sigterm-to-child"),
        pytest.param("SIGKILL", 137, id="external-sigkill-to-child"),
    ],
)
def test_subprocess_supervisor_preserves_failure_when_child_killed_externally(
    tmp_path, kill_signal: str, expected_rc: int
) -> None:
    import os
    import signal

    pid_file = tmp_path / f"child_{kill_signal}.pid"
    script = f"""
import sys
from src.application.trades import process_supervisor

child_code = '''
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_DFL)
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
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(child_pid, getattr(signal, kill_signal))
        assert proc.wait(timeout=5) == expected_rc
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("exit_code", [1, 78])
def test_subprocess_supervisor_preserves_nonzero_child_exit_codes(exit_code: int) -> None:
    script = f"""
import sys
from src.application.trades import process_supervisor

process_supervisor._child_command = lambda _argv: [sys.executable, "-B", "-c", "raise SystemExit({exit_code})"]
raise SystemExit(process_supervisor.run_trade_intake_process([]))
"""
    completed = subprocess.run([sys.executable, "-B", "-c", script], check=False, timeout=10)
    assert completed.returncode == exit_code
