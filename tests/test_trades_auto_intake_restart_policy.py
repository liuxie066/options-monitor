from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from src.application.trades import auto_intake
from src.infrastructure.futu_trade_push import TradeIntakeAuthRequired


def _source(tmp_path: Path, *, reconnect_sec: int = 5) -> dict:
    return {
        "id": "lx",
        "account": "lx",
        "host": "127.0.0.1",
        "port": 11111,
        "state_path": tmp_path / "state.json",
        "audit_path": tmp_path / "audit.jsonl",
        "status_path": tmp_path / "status.json",
        "reconnect_sec": reconnect_sec,
        "account_mapping": {},
        "futu_account_ids": [],
        "backfill": {"enabled": False},
    }


def _backoff_clock(monkeypatch, *, stop_when):
    """Frozen monotonic clock plus the recording stop event the restart loop waits on."""
    waits: list[float] = []
    clock = [0.0]
    monkeypatch.setattr(auto_intake.time, "monotonic", lambda: clock[0])

    class _Stop:
        stopped = False

        def is_set(self):
            return self.stopped

        def set(self):
            self.stopped = True

        def wait(self, seconds):
            waits.append(seconds)
            clock[0] += seconds
            if stop_when(seconds, clock[0]):
                self.stopped = True
            return self.stopped

    return waits, _Stop()


def _run(tmp_path: Path, monkeypatch, listener_type, *, reconnect_sec: int = 5, stop_event=None) -> int:
    monkeypatch.setattr("src.infrastructure.futu_trade_push.OpenDTradePushListener", listener_type)
    return auto_intake._run_listener_source_loop(
        source=_source(tmp_path, reconnect_sec=reconnect_sec),
        repo=object(),
        cfg={},
        cfg_path=tmp_path / "config.json",
        runtime_root=tmp_path,
        runtime_root_source="test",
        intake_cfg={"mode": "dry-run", "enabled": True, "account_mapping": {}, "backfill": {"enabled": False}},
        apply_changes=False,
        receipt_callback=lambda _context: {},
        process_lock=threading.RLock(),
        stop_event=stop_event,
    )


@pytest.mark.parametrize("reason_code,message", [
    ("OPEND_NEEDS_PHONE_VERIFY", "OpenD 需要手机验证码登录"),
    ("OPEND_LOGIN_INVALID", "OpenD 登录已失效，需人工重新登录"),
    ("OPEND_NEEDS_PIC_VERIFY", "OpenD 需要图形验证码登录"),
])
def test_auth_required_stops_without_retry_and_writes_blocked_status(
    tmp_path: Path, monkeypatch, reason_code: str, message: str,
) -> None:
    class _Listener:
        starts = 0

        def __init__(self, **_kwargs):
            self.close_count = 0

        def start(self, **_kwargs):
            type(self).starts += 1
            return None

        def check_health(self):
            raise TradeIntakeAuthRequired(
                error_code=reason_code,
                message=message,
                detail="需要手机验证码",
            )

        def close(self):
            self.close_count += 1

    rc = _run(tmp_path, monkeypatch, _Listener)

    assert rc == auto_intake.TRADE_INTAKE_AUTH_REQUIRED_EXIT_CODE == 78
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status["status"] == "blocked"
    assert status["stage"] == "auth_required"
    assert status["error_code"] == reason_code
    assert status["reason_code"] == reason_code
    assert _Listener.starts == 1


@pytest.mark.parametrize("message,code,auth_required", [
    ("quote not logged in", "OPEND_QOT_NOT_LOGINED", False),
    ("trade not logged in", "OPEND_TRD_NOT_LOGINED", False),
    ("not logged in", "OPEND_API_ERROR", False),
    ("not login", "OPEND_API_ERROR", False),
    ("需要手机验证码", "OPEND_NEEDS_PHONE_VERIFY", True),
    ("需要图形验证码", "OPEND_NEEDS_PIC_VERIFY", True),
    ("登录密码被修改,已退出登录", "OPEND_LOGIN_INVALID", True),
])
def test_real_listener_login_evidence_selects_existing_restart_policy(
    tmp_path: Path, monkeypatch, message, code, auth_required,
):
    from src.infrastructure.futu_trade_push import OpenDTradePushListener

    contexts = []
    history_closed = []
    statuses = []
    write_status = auto_intake._write_listener_status
    waits, stop = _backoff_clock(monkeypatch, stop_when=lambda _seconds, total: total >= 5)

    class Context:
        closed = 0

        def set_handler(self, _handler):
            pass

        def start(self):
            pass

        def get_global_state(self):
            return -1, message

        def close(self):
            self.closed += 1

    class History:
        def __init__(self, **_kwargs):
            pass

        def close(self):
            history_closed.append(self)

    def build_context(_listener, *, on_init_connect_error=None):
        context = Context()
        contexts.append(context)
        return context, object()

    def record_status(*args, **kwargs):
        statuses.append(dict(kwargs))
        return write_status(*args, **kwargs)

    monkeypatch.setattr(OpenDTradePushListener, "_build_default_context", build_context)
    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", History)
    monkeypatch.setattr(auto_intake, "_write_listener_status", record_status)
    monkeypatch.setattr("src.infrastructure.futu_gateway.build_futu_gateway", lambda **_kwargs: pytest.fail("unexpected provider"))
    rc = _run(tmp_path, monkeypatch, OpenDTradePushListener, stop_event=stop)

    assert len(contexts) == 1 and contexts[0].closed == 1
    assert len(history_closed) == 1 and stop.is_set()
    status = json.loads((tmp_path / "status.json").read_text())
    if auth_required:
        assert rc == auto_intake.TRADE_INTAKE_AUTH_REQUIRED_EXIT_CODE == 78
        assert waits == []
        assert status["status"] == "blocked" and status["stage"] == "auth_required"
        assert status["error_code"] == code and status["reason_code"] == code
        assert not any(row["status"] == "reconnecting" for row in statuses)
    else:
        assert rc == 0 and waits == [1] * 5
        reconnecting = [row for row in statuses if row["status"] == "reconnecting"]
        assert len(reconnecting) == 1 and reconnecting[0]["reconnect_delay_sec"] == 5
        assert reconnecting[0]["restart_count"] == 1 and code in reconnecting[0]["last_error"]
        assert status["status"] == "stopped" and status["stage"] == "stop_event"
        assert status["restart_count"] == 1


def test_retryable_disconnect_recovers_and_resets_to_floor(tmp_path: Path, monkeypatch) -> None:
    waits, stop_event = _backoff_clock(monkeypatch, stop_when=lambda seconds, _total: seconds == 0)

    class _Listener:
        starts = 0

        def __init__(self, **_kwargs):
            return None

        def start(self, **_kwargs):
            type(self).starts += 1

        def check_health(self):
            if type(self).starts == 1:
                raise ConnectionResetError("connection reset")

        def close(self):
            return None

    rc = _run(tmp_path, monkeypatch, _Listener, reconnect_sec=5, stop_event=stop_event)

    assert rc == 0
    assert _Listener.starts == 2
    assert waits == [1] * 5 + [0]


def test_retry_backoff_is_capped_at_sixty_seconds(tmp_path: Path, monkeypatch) -> None:
    waits, stop_event = _backoff_clock(monkeypatch, stop_when=lambda _seconds, total: total >= 100)

    class _Listener:
        def __init__(self, **_kwargs):
            return None

        def start(self, **_kwargs):
            return None

        def check_health(self):
            raise ConnectionResetError("connection reset")

        def close(self):
            return None

    rc = _run(tmp_path, monkeypatch, _Listener, reconnect_sec=40, stop_event=stop_event)

    assert rc == 0
    assert waits == [1] * 100
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["restart_count"] == 2


def test_multi_source_auth_stops_sibling_and_propagates_exit_code() -> None:
    sibling_stopped = threading.Event()

    def _runner(source: dict, stop_event: threading.Event) -> int:
        if source["id"] == "auth":
            return auto_intake.TRADE_INTAKE_AUTH_REQUIRED_EXIT_CODE
        assert stop_event.wait(2), "auth result did not stop sibling source"
        sibling_stopped.set()
        return 0

    rc = auto_intake._coordinate_listener_sources(
        [{"id": "auth"}, {"id": "sibling"}],
        run_source=_runner,
    )

    assert rc == auto_intake.TRADE_INTAKE_AUTH_REQUIRED_EXIT_CODE
    assert sibling_stopped.is_set()


def test_source_loop_treats_start_cancellation_as_clean_stop(tmp_path: Path, monkeypatch) -> None:
    from src.infrastructure.futu_trade_push import TradeIntakeStartCancelled

    class _Listener:
        def __init__(self, **_kwargs):
            return None

        def start(self, **_kwargs):
            raise TradeIntakeStartCancelled("cancelled")

        def close(self):
            return None

    rc = _run(tmp_path, monkeypatch, _Listener, stop_event=threading.Event())

    assert rc == 0
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status["status"] == "stopped"
    assert status["stage"] == "start_cancelled"


def test_multi_source_crash_stops_sibling_and_returns_failure() -> None:
    sibling_stopped = threading.Event()

    def _runner(source: dict, stop_event: threading.Event) -> int:
        if source["id"] == "crash":
            raise RuntimeError("boom")
        assert stop_event.wait(2), "crashed source did not stop sibling source"
        sibling_stopped.set()
        return 0

    rc = auto_intake._coordinate_listener_sources(
        [{"id": "crash"}, {"id": "sibling"}],
        run_source=_runner,
    )

    assert rc == 1
    assert sibling_stopped.is_set()


@pytest.mark.parametrize("first_code", [0, 1, 7, 78])
def test_multi_source_shutdown_is_bounded_when_sibling_ignores_stop(first_code: int) -> None:
    release_sibling = threading.Event()
    sibling_entered = threading.Event()
    workers: list[threading.Thread] = []

    def _runner(source: dict, stop_event: threading.Event) -> int:
        workers.append(threading.current_thread())
        if source["id"] == "first":
            assert sibling_entered.wait(2)
            return first_code
        sibling_entered.set()
        assert stop_event.wait(2)
        assert release_sibling.wait(3)
        return 0

    started_at = time.monotonic()
    try:
        rc = auto_intake._coordinate_listener_sources(
            [{"id": "first"}, {"id": "stuck"}],
            run_source=_runner,
            shutdown_timeout_sec=0.05,
        )
        elapsed = time.monotonic() - started_at
        assert rc == (first_code or 1)
        assert elapsed < 1
    finally:
        release_sibling.set()
        for worker in workers:
            worker.join(timeout=2)
        assert len(workers) == 2 and not any(worker.is_alive() for worker in workers)


def test_multi_source_blocked_auth_status_cannot_report_success(tmp_path: Path, monkeypatch) -> None:
    auth_blocked = threading.Event()
    release_auth = threading.Event()
    workers: list[threading.Thread] = []
    history_closed = []
    auth_results = []
    original_status = auto_intake._write_listener_status

    class Listener:
        def __init__(self, **_kwargs):
            pass

        def start(self, **_kwargs):
            pass

        def check_health(self):
            raise TradeIntakeAuthRequired(
                error_code="OPEND_NEEDS_PHONE_VERIFY", message="phone verification required", detail="fixture",
            )

        def close(self):
            pass

    class History:
        def __init__(self, **_kwargs):
            pass

        def close(self):
            history_closed.append(True)

    def write_status(*args, **kwargs):
        if kwargs.get("stage") == "auth_required":
            auth_blocked.set()
            assert release_auth.wait(3)
        return original_status(*args, **kwargs)

    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", History)
    monkeypatch.setattr(auto_intake, "_write_listener_status", write_status)
    monkeypatch.setattr("src.infrastructure.futu_gateway.build_futu_gateway", lambda **_: pytest.fail("unexpected provider"))
    monkeypatch.setattr(auto_intake, "run_history_backfill", lambda **_: pytest.fail("unexpected backfill"))

    def run_source(source, stop_event):
        workers.append(threading.current_thread())
        if source["id"] == "auth":
            code = _run(tmp_path, monkeypatch, Listener, stop_event=stop_event)
            auth_results.append(code)
            return code
        assert auth_blocked.wait(2)
        assert stop_event.is_set()
        return 0

    started_at = time.monotonic()
    try:
        rc = auto_intake._coordinate_listener_sources(
            [{"id": "auth"}, {"id": "sibling"}], run_source=run_source, shutdown_timeout_sec=0.05,
        )
        assert auth_blocked.is_set() and not auth_results
        assert rc == 1
        assert time.monotonic() - started_at < 1
    finally:
        release_auth.set()
        for worker in workers:
            worker.join(timeout=2)
        assert len(workers) == 2 and not any(worker.is_alive() for worker in workers)
    assert auth_results == [78] and history_closed == [True]
    assert json.loads((tmp_path / "status.json").read_text())["stage"] == "auth_required"


@pytest.mark.parametrize("first_code,later_code,expected", [
    (0, 78, 78), (7, 78, 78), (78, 7, 78), (7, 9, 7), (0, 0, 0),
])
def test_multi_source_result_priority_after_sibling_within_deadline(first_code, later_code, expected) -> None:
    sibling_returned = threading.Event()

    def run_source(source, stop_event):
        if source["id"] == "sibling":
            sibling_returned.set()
            return first_code
        assert sibling_returned.wait(2)
        # The first worker sets stop only after publishing its result.
        assert stop_event.wait(2)
        return later_code

    assert auto_intake._coordinate_listener_sources(
        [{"id": "sibling"}, {"id": "auth"}], run_source=run_source,
    ) == expected


@pytest.mark.parametrize("boundary,expected", [("late_auth", 78), ("missing", 1), ("alive", 1)])
def test_multi_source_final_join_result_boundary(monkeypatch, boundary, expected) -> None:
    from collections import deque
    import queue

    pending = deque([0])
    joins = []
    created = []

    class Results:
        def get(self, *, timeout):
            return pending.popleft()

        def get_nowait(self):
            if pending:
                return pending.popleft()
            raise queue.Empty

    class Worker:
        def __init__(self, **kwargs):
            self.name = kwargs["name"]
            created.append(self)

        def start(self):
            pass

        def join(self, *, timeout):
            joins.append(timeout)
            if self is created[-1] and boundary != "missing":
                pending.append(78 if boundary == "late_auth" else 0)

        def is_alive(self):
            return boundary == "alive" and self is created[-1]

    monkeypatch.setattr(auto_intake.queue, "Queue", Results)
    monkeypatch.setattr(auto_intake.threading, "Thread", Worker)
    monkeypatch.setattr(auto_intake.time, "monotonic", lambda: 0)
    logs = []
    monkeypatch.setattr(auto_intake, "_log", logs.append)
    assert auto_intake._coordinate_listener_sources(
        [{"id": "first"}, {"id": "last"}], run_source=lambda *_: pytest.fail("fake worker ran"),
        shutdown_timeout_sec=0,
    ) == expected
    assert joins == [0, 0] and not pending
    if boundary in {"missing", "alive"}:
        assert any("shutdown incomplete" in line for line in logs)


def test_multi_source_joins_share_one_deadline(monkeypatch) -> None:
    from collections import deque

    clock = [0.0]
    pending = deque([0, 0, 0])
    joins = []
    waits = []

    class Results:
        def get(self, *, timeout):
            waits.append(timeout)
            return pending.popleft()

    class Worker:
        def __init__(self, **kwargs):
            self.name = kwargs["name"]

        def start(self):
            pass

        def join(self, *, timeout):
            joins.append(timeout)
            clock[0] += timeout

        def is_alive(self):
            return False

    monkeypatch.setattr(auto_intake.queue, "Queue", Results)
    monkeypatch.setattr(auto_intake.threading, "Thread", Worker)
    monkeypatch.setattr(auto_intake.time, "monotonic", lambda: clock[0])
    assert auto_intake._coordinate_listener_sources(
        [{"id": str(index)} for index in range(3)], run_source=lambda *_: pytest.fail("fake worker ran"),
        shutdown_timeout_sec=0.5,
    ) == 0
    assert joins == [0.5, 0, 0] and clock == [0.5]
    assert waits == ([0.2] * 3 if auto_intake.os.name == "nt" else [None, 0.5, 0.5])


def test_multi_source_external_stop_event_wakes_coordinator_and_enforces_deadline(
    monkeypatch,
) -> None:
    logs: list[str] = []
    monkeypatch.setattr(auto_intake, "_log", logs.append)
    started = threading.Event()
    release = threading.Event()
    stop_event = threading.Event()

    def _stubborn_source(_source: dict, _stop: threading.Event) -> int:
        started.set()
        release.wait(10)
        return 0

    def _trigger_stop() -> None:
        started.wait(2)
        time.sleep(0.05)
        stop_event.set()

    trigger = threading.Thread(target=_trigger_stop, daemon=True)
    trigger.start()
    started_at = time.monotonic()
    try:
        rc = auto_intake._coordinate_listener_sources(
            [{"id": "lx"}, {"id": "sy"}],
            run_source=_stubborn_source,
            shutdown_timeout_sec=0.15,
            stop_event=stop_event,
        )
        elapsed = time.monotonic() - started_at
    finally:
        release.set()
        trigger.join(timeout=2)

    assert rc == 1
    assert elapsed < 2.0
    assert any("shutdown incomplete" in line for line in logs)


def test_multi_source_real_sigterm_deadline_starts_at_signal_without_polling_slop(
    monkeypatch,
) -> None:
    import os
    import signal

    if not hasattr(signal, "SIGTERM"):
        pytest.skip("SIGTERM unavailable on this platform")

    logs: list[str] = []
    monkeypatch.setattr(auto_intake, "_log", logs.append)
    started_count = 0
    started_lock = threading.Lock()
    both_started = threading.Event()
    release = threading.Event()
    stop_event = auto_intake._SignalSafeStopEvent()
    signal_sent_at: list[float] = []

    def _stubborn_source(_source: dict, _stop: threading.Event) -> int:
        nonlocal started_count
        with started_lock:
            started_count += 1
            if started_count == 2:
                both_started.set()
        release.wait(5)
        return 0

    prev_handler = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop_event.set())

    def _send_sigterm() -> None:
        both_started.wait(2)
        time.sleep(0.008)
        signal_sent_at.append(time.monotonic())
        os.kill(os.getpid(), signal.SIGTERM)

    sender = threading.Thread(target=_send_sigterm, daemon=True)
    sender.start()
    try:
        rc = auto_intake._coordinate_listener_sources(
            [{"id": "lx"}, {"id": "sy"}],
            run_source=_stubborn_source,
            shutdown_timeout_sec=0.15,
            stop_event=stop_event,
        )
        finished_at = time.monotonic()
    finally:
        signal.signal(signal.SIGTERM, prev_handler)
        release.set()
        sender.join(timeout=2)

    assert rc == 1
    assert signal_sent_at
    assert stop_event.set_at_monotonic is not None
    elapsed_from_signal = finished_at - signal_sent_at[0]
    # Must enforce the 0.15s budget directly from signal delivery rather than waiting
    # an extra 0.2s polling slice (~0.30s).
    assert elapsed_from_signal < 0.24
    assert any("shutdown incomplete" in line for line in logs)


def test_multi_source_rejects_late_zero_result_after_shutdown_deadline(
    monkeypatch,
) -> None:
    logs: list[str] = []
    monkeypatch.setattr(auto_intake, "_log", logs.append)
    started_count = 0
    started_lock = threading.Lock()
    both_started = threading.Event()
    stop_event = auto_intake._SignalSafeStopEvent()

    def _slow_zero_source(_source: dict, stop: threading.Event) -> int:
        nonlocal started_count
        with started_lock:
            started_count += 1
            if started_count == 2:
                both_started.set()
        stop.wait(2)
        # Finish with 0 AFTER the 0.15s shutdown budget expires.
        time.sleep(0.21)
        return 0

    def _trigger_stop() -> None:
        both_started.wait(2)
        time.sleep(0.008)
        stop_event.set()

    trigger = threading.Thread(target=_trigger_stop, daemon=True)
    trigger.start()
    try:
        rc = auto_intake._coordinate_listener_sources(
            [{"id": "lx"}, {"id": "sy"}],
            run_source=_slow_zero_source,
            shutdown_timeout_sec=0.15,
            stop_event=stop_event,
        )
    finally:
        trigger.join(timeout=2)

    assert rc == 1
    assert any("shutdown incomplete" in line for line in logs)


def test_multi_source_keyboard_interrupt_preserves_clean_cancellation(monkeypatch) -> None:
    stop = threading.Event()
    joins = []

    class Results:
        def get(self, *, timeout):
            raise KeyboardInterrupt

    class Worker:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            pass

        def join(self, *, timeout):
            joins.append(timeout)

    monkeypatch.setattr(auto_intake.queue, "Queue", Results)
    monkeypatch.setattr(auto_intake.threading, "Thread", Worker)
    monkeypatch.setattr(auto_intake.threading, "Event", lambda: stop)
    assert auto_intake._coordinate_listener_sources(
        [{"id": "one"}, {"id": "two"}], run_source=lambda *_: pytest.fail("fake worker ran"),
        shutdown_timeout_sec=0.05,
    ) == 0
    assert stop.is_set() and joins == [0.05, 0.05]


def test_order_hints_coalesce_to_one_probe_and_deal_backfill(tmp_path: Path, monkeypatch) -> None:
    stop = threading.Event()
    clock = [0.0]
    calls = []
    monkeypatch.setattr(auto_intake.time, "monotonic", lambda: clock[0])

    class Listener:
        def __init__(self, *, on_order_hint, **_kwargs):
            self.on_order_hint = on_order_hint

        def start(self, **_kwargs):
            for order_id in ("o1", "o1", "o2"):
                self.on_order_hint({
                    "futu_account_id": "123", "environment": "REAL",
                    "market": "HK", "order_id": order_id,
                })
            self.on_order_hint({
                "futu_account_id": "456", "environment": "REAL",
                "market": "HK", "order_id": "wrong",
            })

        def check_health(self):
            pass

        def close(self):
            pass

    class Client:
        def __init__(self, **_kwargs):
            pass

        def probe_order_hint(self, **kwargs):
            calls.append(("order", kwargs))
            return {"found": True, "dealt_qty": "2"}

        def fetch(self, **_kwargs):
            raise AssertionError("fake backfill should intercept")

        def close(self):
            pass

    def backfill(**_kwargs):
        calls.append(("deals", None))
        if calls.count(("deals", None)) == 1:
            clock[0] += 31
        else:
            stop.set()
        return {"ok": True, "finished_at_utc": "now", "deal_count": 0,
                "applied_count": 0, "skipped_duplicate_count": 0,
                "failed_count": 0, "unresolved_count": 0}

    monkeypatch.setattr("src.infrastructure.futu_trade_push.OpenDTradePushListener", Listener)
    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", Client)
    monkeypatch.setattr(auto_intake, "run_history_backfill", backfill)
    source = _source(tmp_path)
    source.update(
        account_mapping={"123": "lx"}, futu_account_ids=["123"],
        backfill={"enabled": True, "startup_check": False, "interval_sec": 300},
        settlement_observation={"enabled": False},
    )
    rc = auto_intake._run_listener_source_loop(
        source=source, repo=object(), cfg={}, cfg_path=tmp_path / "config.json",
        runtime_root=tmp_path, runtime_root_source="test",
        intake_cfg={"mode": "dry-run", "enabled": True, "account_mapping": {"123": "lx"},
                    "backfill": source["backfill"]},
        apply_changes=False, receipt_callback=lambda _context: {},
        process_lock=threading.RLock(), stop_event=stop,
    )
    assert rc == 0
    assert calls == [
        ("order", {"futu_account_id": "123", "order_id": "o1"}),
        ("deals", None),
        ("order", {"futu_account_id": "123", "order_id": "o2"}),
        ("deals", None),
    ]


def test_order_hint_query_failure_retries_without_fabricated_deal(tmp_path: Path, monkeypatch) -> None:
    stop = threading.Event()
    clock = [0.0]
    calls = []
    monkeypatch.setattr(auto_intake.time, "monotonic", lambda: clock[0])

    class Listener:
        def __init__(self, *, on_order_hint, **_kwargs):
            self.on_order_hint = on_order_hint

        def start(self, **_kwargs):
            self.on_order_hint({
                "futu_account_id": "123", "environment": "REAL",
                "market": "HK", "order_id": "o1",
            })

        def check_health(self):
            pass

        def close(self):
            pass

    class Client:
        def __init__(self, **_kwargs):
            pass

        def probe_order_hint(self, **_kwargs):
            calls.append("order")
            if calls.count("order") == 1:
                raise RuntimeError("order query failed")
            return {"found": True}

        def fetch(self, **_kwargs):
            raise AssertionError("fake backfill should intercept")

        def close(self):
            pass

    def backfill(**_kwargs):
        calls.append("deals")
        if calls.count("deals") == 1:
            clock[0] += 31
            return {"ok": False, "finished_at_utc": "now", "deal_count": 0,
                    "applied_count": 0, "skipped_duplicate_count": 0,
                    "failed_count": 1, "unresolved_count": 0}
        stop.set()
        return {"ok": True, "finished_at_utc": "now", "deal_count": 0,
                "applied_count": 0, "skipped_duplicate_count": 0,
                "failed_count": 0, "unresolved_count": 0}

    monkeypatch.setattr("src.infrastructure.futu_trade_push.OpenDTradePushListener", Listener)
    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", Client)
    monkeypatch.setattr(auto_intake, "run_history_backfill", backfill)
    source = _source(tmp_path)
    source.update(
        account_mapping={"123": "lx"}, futu_account_ids=["123"],
        backfill={"enabled": True, "startup_check": False, "interval_sec": 300},
        settlement_observation={"enabled": False},
    )
    assert auto_intake._run_listener_source_loop(
        source=source, repo=object(), cfg={}, cfg_path=tmp_path / "config.json",
        runtime_root=tmp_path, runtime_root_source="test",
        intake_cfg={"mode": "dry-run", "enabled": True, "account_mapping": {"123": "lx"},
                    "backfill": source["backfill"]},
        apply_changes=False, receipt_callback=lambda _context: {},
        process_lock=threading.RLock(), stop_event=stop,
    ) == 0
    assert calls == ["order", "deals", "order", "deals"]


def test_order_hint_cancellation_skips_deal_query(tmp_path: Path, monkeypatch) -> None:
    stop = threading.Event()
    calls = []

    class Listener:
        def __init__(self, *, on_order_hint, **_kwargs):
            self.on_order_hint = on_order_hint

        def start(self, **_kwargs):
            self.on_order_hint({
                "futu_account_id": "123", "environment": "REAL",
                "market": "HK", "order_id": "o1",
            })

        def check_health(self):
            pass

        def close(self):
            pass

    class Client:
        def __init__(self, **_kwargs):
            pass

        def probe_order_hint(self, **_kwargs):
            calls.append("order")
            stop.set()
            return {"found": True}

        def fetch(self, **_kwargs):
            raise AssertionError("cancelled backfill must not query deals")

        def close(self):
            pass

    monkeypatch.setattr("src.infrastructure.futu_trade_push.OpenDTradePushListener", Listener)
    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", Client)
    monkeypatch.setattr(auto_intake, "run_history_backfill",
                        lambda **_kwargs: pytest.fail("cancelled backfill must not run"))
    source = _source(tmp_path)
    source.update(
        account_mapping={"123": "lx"}, futu_account_ids=["123"],
        backfill={"enabled": True, "startup_check": False, "interval_sec": 300},
        settlement_observation={"enabled": False},
    )
    assert auto_intake._run_listener_source_loop(
        source=source, repo=object(), cfg={}, cfg_path=tmp_path / "config.json",
        runtime_root=tmp_path, runtime_root_source="test",
        intake_cfg={"mode": "dry-run", "enabled": True, "account_mapping": {"123": "lx"},
                    "backfill": source["backfill"]},
        apply_changes=False, receipt_callback=lambda _context: {},
        process_lock=threading.RLock(), stop_event=stop,
    ) == 0
    assert calls == ["order"]


@pytest.mark.parametrize("account", ["lx", "sy"])
@pytest.mark.parametrize("market", ["HK", "US"])
def test_generation_is_published_before_startup_recovery(tmp_path, monkeypatch, account, market):
    from datetime import datetime, timedelta, timezone
    from src.application.trades import listener_watchdog as watchdog
    from src.application.trades.listener_status import classify_listener

    stop = threading.Event()
    source = _source(tmp_path)
    source.update(id=account, account=account)
    now = datetime(2026, 12, 5, 5, 1, 14, tzinfo=timezone.utc)
    old = {"source_id": account, "account": account, "status": "listening",
           "started_at_utc": (now - timedelta(hours=1)).isoformat(),
           "last_heartbeat_utc": (now - timedelta(minutes=1)).isoformat()}
    source["status_path"].write_text(json.dumps(old))
    assert classify_listener(old, active=True, now=now, service_started_at=now) == "unknown"
    monkeypatch.setattr(auto_intake, "utc_now", lambda: now.isoformat())
    monkeypatch.setattr(auto_intake, "resolve_execution_inbox_path", lambda _repo, path: path)
    monkeypatch.setattr(auto_intake, "recover_trade_intake_receipts", lambda **_: {})
    observed = []
    def recover(**_kwargs):
        stop.set()
        # Capture the file before this first slow recovery operation returns.
        observed.append(json.loads(source["status_path"].read_text()))
        return {}

    class Client:
        def __init__(self, **_kwargs):
            pass

        def start(self, *, cancel_event, **_kwargs):
            assert cancel_event.is_set()
            raise auto_intake.TradeIntakeStartCancelled()

        def close(self):
            pass

    monkeypatch.setattr(auto_intake, "_reconcile_source_completion", recover)
    monkeypatch.setattr("src.infrastructure.futu_trade_push.OpenDTradePushListener", Client)
    monkeypatch.setattr("src.infrastructure.futu_history_deals.OpenDHistoryDealClient", Client)
    assert auto_intake._run_listener_source_loop(
        source=source, repo=object(), cfg={"market": market}, cfg_path=tmp_path / "config.json",
        runtime_root=tmp_path, runtime_root_source="test", intake_cfg={"enabled": True, "mode": "auto", "account_mapping": {}},
        apply_changes=True, receipt_callback=lambda _: {}, process_lock=threading.RLock(), stop_event=stop,
    ) == 0
    assert len(observed) == 1
    state = observed[0]
    assert state["started_at_utc"] == now.isoformat()
    assert state["status"] == state["listener_connection_state"] == "starting"
    assert state["stage"] == "listener_boot"
    assert state["source_id"] == state["account"] == account
    assert state["restart_count"] == 0
    assert classify_listener(state, active=True, now=now, service_started_at=now) == "starting"
    assert watchdog.check_source(
        base=tmp_path, config={}, unit="options-monitor-trade-intake.service", market=market.lower(),
        source=source, status=state, active=True, now=now + timedelta(seconds=53),
        service_started_at=now, status_missing=False,
    ) == "suppressed"
    assert not (tmp_path / "output_shared/state/system_alerts.json").exists()
    watchdog_state = json.loads((tmp_path / "output_shared/state/trade_intake_watchdog.json").read_text())
    entry, = watchdog_state["sources"].values()
    assert entry["startup_since"] == now.isoformat()
    assert "first_observed_bad_at" not in entry
    final = json.loads(source["status_path"].read_text())
    assert final["status"] == final["listener_connection_state"] == "stopped"
    assert final["started_at_utc"] == now.isoformat()


def test_boot_and_ready_transitions_preserve_generation_on_reconnect(tmp_path, monkeypatch):
    _, stop = _backoff_clock(monkeypatch, stop_when=lambda *_: False)
    writes = []
    write_status = auto_intake._write_listener_status

    def record(path, state, **kwargs):
        write_status(path, state, **kwargs)
        writes.append(json.loads(path.read_text()))

    class Listener:
        starts = 0
        health_checks = 0

        def __init__(self, **_kwargs):
            pass

        def start(self, **_kwargs):
            self.starts += 1

        def check_health(self):
            self.health_checks += 1
            if self.health_checks == 2:
                raise ConnectionResetError("synthetic disconnect after ready")
            if self.starts == 2:
                stop.set()

        def close(self):
            pass

    monkeypatch.setattr(auto_intake, "_write_listener_status", record)
    assert _run(tmp_path, monkeypatch, Listener, stop_event=stop) == 0
    assert len({state["started_at_utc"] for state in writes}) == 1
    assert [state["restart_count"] for state in writes if state["stage"] == "listener_boot"] == [0]
    for count in (0, 1):
        started, = [state for state in writes if state["stage"] == "listener_started"
                    and state["restart_count"] == count]
        ready, = [state for state in writes if state["stage"] == "listener_health_confirmed"
                  and state["restart_count"] == count]
        assert started["listener_connection_state"] == "starting"
        assert ready["listener_connection_state"] == "ready"
        assert writes.index(started) < writes.index(ready)
    disconnected, = [state for state in writes if state["stage"] == "listener_exception"]
    assert disconnected["restart_count"] == 1
    assert disconnected["status"] == disconnected["listener_connection_state"] == "reconnecting"
    assert writes[-1]["status"] == writes[-1]["listener_connection_state"] == "stopped"


def test_idle_history_worker_released_without_restarting_push(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src.infrastructure import futu_history_deals as history

    clock = [0]
    events = []
    stop = threading.Event()
    wakeup = threading.Event()
    times = iter([30, 60, 89, 90, 300])

    def advance(_timeout):
        instant = next(times, None)
        if instant is None:
            stop.set()
        else:
            clock[0] = instant

    wakeup.wait = advance
    monkeypatch.setattr(auto_intake, "threading", SimpleNamespace(Event=lambda: wakeup, Lock=threading.Lock))
    monkeypatch.setattr(auto_intake.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(auto_intake, "trade_inbox_summary", lambda *a, **kw: {})
    monkeypatch.setattr(auto_intake, "list_retryable_trade_payloads", lambda *a, **kw: [])
    monkeypatch.setattr(auto_intake, "_refresh_lifecycle_delivery_status", lambda *a, **kw: None)
    monkeypatch.setattr(auto_intake, "_write_listener_status", lambda *a, **kw: None)

    def gateway(**kwargs):
        events.append(("query_open", clock[0]))
        return SimpleNamespace(close=lambda: events.append(("query_close", clock[0])))

    monkeypatch.setattr(history, "build_futu_gateway", gateway)
    monkeypatch.setattr(history, "_query_history_deals", lambda **kw: ([], {}))
    monkeypatch.setattr("src.infrastructure.futu_trade_push.OpenDTradePushListener", lambda **kw: SimpleNamespace(
        start=lambda **kw: events.append(("push_start", clock[0])),
        check_health=lambda: None, close=lambda: events.append(("push_stop", clock[0])),
    ))

    def backfill(**kwargs):
        kwargs["history_deals_fn"](futu_account_ids=["123"], lookback_hours=1)
        return {"ok": True}

    def fees(**kwargs):
        kwargs["provider"].fetch_history_deals(physical_account_ids=["123"], lookback_hours=1)
        return {}, []

    monkeypatch.setattr(auto_intake, "run_history_backfill", backfill)
    monkeypatch.setattr(auto_intake, "_run_fee_sync_cycle", fees)
    monkeypatch.setattr(auto_intake, "_drain_fee_target_queue",
                        lambda queue: {("富途", "lx", "123", "first"): None} if clock[0] == 30 else {})
    source = {**_source(tmp_path), "backfill": {"enabled": True, "interval_sec": 300}}
    assert auto_intake._run_listener_source_loop(
        source=source, repo=object(), cfg={}, cfg_path=tmp_path / "config.json",
        runtime_root=tmp_path, runtime_root_source="test", apply_changes=False,
        intake_cfg={"mode": "dry-run", "enabled": True, "account_mapping": {}},
        receipt_callback=lambda _: {}, process_lock=threading.RLock(), stop_event=stop,
    ) == 0
    assert events == [
        ("push_start", 0), ("query_open", 0), ("query_close", 90),
        ("query_open", 300), ("push_stop", 300), ("query_close", 300),
    ]


def test_idle_settlement_gateways_release_between_heartbeats(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src.infrastructure.futu_gateway import FutuGateway

    clock = [0.0]
    release_cutoffs: list[float] = []
    stop = threading.Event()
    wakeup = threading.Event()
    times = iter([10.0, 61.0])

    def advance(_timeout):
        instant = next(times, None)
        if instant is None:
            stop.set()
        else:
            clock[0] = instant

    wakeup.wait = advance
    monkeypatch.setattr(auto_intake, "threading", SimpleNamespace(Event=lambda: wakeup, Lock=threading.Lock))
    monkeypatch.setattr(auto_intake.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(auto_intake, "trade_inbox_summary", lambda *a, **kw: {})
    monkeypatch.setattr(auto_intake, "list_retryable_trade_payloads", lambda *a, **kw: [])
    monkeypatch.setattr(auto_intake, "_refresh_lifecycle_delivery_status", lambda *a, **kw: None)
    monkeypatch.setattr(auto_intake, "_write_listener_status", lambda *a, **kw: None)
    monkeypatch.setattr(auto_intake, "resolve_execution_inbox_path", lambda _repo, path: path)
    monkeypatch.setattr(auto_intake, "_reconcile_source_completion", lambda **_kw: {})
    monkeypatch.setattr(auto_intake, "recover_trade_intake_receipts", lambda **_kw: {})
    monkeypatch.setattr(auto_intake, "append_lifecycle_attempt_checkpoint_seal", lambda *a, **kw: None)
    monkeypatch.setattr(auto_intake, "recover_order_fee_targets", lambda *a, **kw: {"targets": [], "selection_cursor": {"after": None}, "candidate_count": 0, "issues": []})
    monkeypatch.setattr(
        auto_intake,
        "reconcile_due_lifecycle_cases_for_source",
        lambda *a, **kw: {
            "schema_version": "settlement_due_runtime.v1",
            "local_reconciliation": {"case_count": 1, "results": []},
            "provider_results": [],
        },
    )
    monkeypatch.setattr(auto_intake, "resolve_wheel_config", lambda *a, **kw: {})
    monkeypatch.setattr("src.application.bot.control.attribution_operations.recover_attribution_operations", lambda **_kw: {"next_cursor": ""})
    monkeypatch.setattr("src.application.trades.attribution.reconcile_trade_attribution_source", lambda *a, **kw: {})

    class FakeGateway(FutuGateway):
        def release_idle_queries(self, *, idle_before: float) -> None:
            release_cutoffs.append(idle_before)

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "src.infrastructure.futu_gateway.build_futu_gateway",
        lambda **kw: FakeGateway(client=None, backend=SimpleNamespace(), host=kw["host"], port=kw["port"]),
    )
    monkeypatch.setattr(
        "src.infrastructure.futu_trade_push.OpenDTradePushListener",
        lambda **kw: SimpleNamespace(start=lambda **kw: None, check_health=lambda: None, close=lambda: None),
    )
    monkeypatch.setattr(
        "src.infrastructure.futu_history_deals.OpenDHistoryDealClient",
        lambda **kw: SimpleNamespace(close=lambda: None),
    )
    wakeups = []
    source = {**_source(tmp_path), "settlement_observation": {"enabled": True}}
    rc = auto_intake._run_listener_source_loop(
        source=source,
        repo=object(),
        cfg={},
        cfg_path=tmp_path / "config.json",
        runtime_root=tmp_path,
        runtime_root_source="test",
        apply_changes=True,
        intake_cfg={"mode": "apply", "enabled": True, "account_mapping": {}},
        receipt_callback=lambda _: {},
        process_lock=threading.RLock(),
        stop_event=stop,
        lifecycle_dispatcher_wakeup_fn=lambda: wakeups.append(clock[0]),
    )
    assert rc == 0
    # release_idle_queries ran on tick t=10.0 as well (not deferred until next 60s heartbeat).
    assert any(cutoff == pytest.approx(-50.0) for cutoff in release_cutoffs), release_cutoffs
    assert wakeups == [0.0, 61.0]
