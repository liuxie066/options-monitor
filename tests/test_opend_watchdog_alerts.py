"""Minimal tests for OpenD watchdog error mapping + alert rate limit."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.application import system_alerts
from tests.notification_format_assertions import assert_mobile_flat_markdown


def test_repaired_state_with_existing_unknown_incident_still_suppresses(monkeypatch, tmp_path: Path) -> None:
    from src.application.multi_tick import opend_guard

    sends = []

    def send(*args):
        sends.append(args)
        return dict(delivery_confirmed=False, provider="fixture", fallback_used=False, attempted=True)

    monkeypatch.setattr(system_alerts, "_send", send)
    assert system_alerts.report_system_failure(
        base=tmp_path, config=_cfg(), unit="OpenD", market="all", account="all",
        failure_code="OPEND_LOGIN_ACTION_REQUIRED", stage="watchdog", run_id="fixture",
        rc=1, first_error_at="2026-01-01T00:00:00+00:00", opend_login_state="OPEND_LOGIN_INVALID",
    ) == "unconfirmed"
    path = tmp_path / "output_shared/state/system_alerts.json"
    original = path.read_bytes()
    path.write_text("{broken")
    fields = dict(base=tmp_path, cfg=_cfg(opend_alert_burst_max=1), error_code="OPEND_LOGIN_INVALID",
                  message_text="invalid", skip_consecutive_gate=True)
    assert not opend_guard.send_opend_alert(**fields)
    path.write_bytes(original)
    assert not opend_guard.send_opend_alert(**fields)
    assert not opend_guard.send_opend_alert(**fields)
    assert len(sends) == 1
    assert path.read_bytes() == original


def test_presend_state_repair_retries_once_with_burst_one(monkeypatch, tmp_path: Path, capsys) -> None:
    from src.application.multi_tick import opend_guard

    path = tmp_path / "output_shared/state/system_alerts.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken")
    sends = []
    monkeypatch.setattr(system_alerts, "select_notification_delivery_adapter", _adapter(
        lambda **kwargs: sends.append(kwargs) or {"delivery_confirmed": True},
    ))
    fields = dict(base=tmp_path, cfg=_cfg(opend_alert_after_consecutive_failures=1, opend_alert_burst_max=1),
                  error_code="OPEND_LOGIN_INVALID", message_text="invalid")
    assert not opend_guard.send_opend_alert(**fields)
    assert sends == []
    assert "<3>OPEND_ALERT_INFRA_FAILED" in capsys.readouterr().err
    state = json.loads(opend_guard.opend_alert_rl_path(tmp_path).read_text())
    assert state["last_sent_utc_by_error"] == {}
    assert state["last_delivery_status_by_error"] == {}
    assert state["recent_sent"] == []
    assert state["consecutive_fail_state"]["project"]["count"] == 1
    assert path.read_text() == "{broken"

    path.write_text("{}")
    assert opend_guard.send_opend_alert(**fields)
    assert not opend_guard.send_opend_alert(**fields)
    assert len(sends) == 1
    state = json.loads(opend_guard.opend_alert_rl_path(tmp_path).read_text())
    assert state["consecutive_fail_state"]["project"]["count"] == 3


@pytest.mark.parametrize("outcome", ["unconfirmed", "unconfigured", "suppressed", "exception"])
def test_unproven_report_outcome_keeps_reservation(monkeypatch, tmp_path: Path, outcome) -> None:
    from src.application.multi_tick import opend_guard

    calls = []

    def report(**kwargs):
        calls.append(kwargs)
        if outcome == "exception":
            raise OSError("unproven stage")
        return outcome

    monkeypatch.setattr(opend_guard, "report_system_failure", report)
    fields = dict(base=tmp_path, cfg=_cfg(), error_code="OPEND_LOGIN_INVALID",
                  message_text="invalid", skip_consecutive_gate=True)
    assert not opend_guard.send_opend_alert(**fields)
    before = opend_guard.opend_alert_rl_path(tmp_path).read_bytes()
    assert not opend_guard.send_opend_alert(**fields)
    assert opend_guard.opend_alert_rl_path(tmp_path).read_bytes() == before
    assert len(calls) == 1


def test_post_send_state_read_failure_keeps_unknown_reservation(monkeypatch, tmp_path: Path) -> None:
    from src.application.multi_tick import opend_guard

    sends = []
    original_read = system_alerts._read_state

    def read(path):
        if sends:
            raise OSError("post-send read")
        return original_read(path)

    monkeypatch.setattr(system_alerts, "_read_state", read)
    monkeypatch.setattr(system_alerts, "select_notification_delivery_adapter", _adapter(
        lambda **kwargs: sends.append(kwargs) or {"delivery_confirmed": True},
    ))
    fields = dict(base=tmp_path, cfg=_cfg(), error_code="OPEND_LOGIN_INVALID",
                  message_text="invalid", skip_consecutive_gate=True)
    assert not opend_guard.send_opend_alert(**fields)
    assert not opend_guard.send_opend_alert(**fields)
    assert len(sends) == 1
    state = json.loads(opend_guard.opend_alert_rl_path(tmp_path).read_text())
    assert state["last_delivery_status_by_error"]["project::OPEND_LOGIN_ACTION_REQUIRED"] == "delivery_unknown"


def test_presend_release_preserves_other_state(monkeypatch, tmp_path: Path) -> None:
    from copy import deepcopy
    from src.application.multi_tick import opend_guard

    expected = {}

    def fail(**kwargs):
        path = opend_guard.opend_alert_rl_path(tmp_path)
        state = json.loads(path.read_text())
        key = "project::OPEND_LOGIN_ACTION_REQUIRED"
        ts = state["last_sent_utc_by_error"][key]
        own_record = state["recent_sent"][0]
        state["recent_sent"].extend([
            {"ts": ts, "scope": "other", "family": own_record["family"]},
            {"ts": ts, "scope": "project", "family": "OPEND_RATE_LIMIT"},
            {"ts": ts, "family": own_record["family"]}, "opaque",
        ])
        state["last_sent_utc_by_error"]["other::OPEND_LOGIN_ACTION_REQUIRED"] = ts
        state["last_delivery_status_by_error"]["other::OPEND_LOGIN_ACTION_REQUIRED"] = "delivery_unknown"
        state["consecutive_fail_state"] = {"project": {"count": 7, "last_ok_utc": "retained"}}
        state["unrelated"] = {"retained": True}
        path.write_text(json.dumps(state))
        expected.update(deepcopy(state))
        del expected["last_sent_utc_by_error"][key]
        del expected["last_delivery_status_by_error"][key]
        expected["recent_sent"] = expected["recent_sent"][1:]
        raise system_alerts.SystemAlertPreSendFailure("fixture")

    monkeypatch.setattr(opend_guard, "report_system_failure", fail)
    assert not opend_guard.send_opend_alert(
        tmp_path, _cfg(), error_code="OPEND_LOGIN_INVALID", message_text="invalid", skip_consecutive_gate=True,
    )
    assert json.loads(opend_guard.opend_alert_rl_path(tmp_path).read_text()) == expected


@pytest.mark.parametrize("change", ["new_incident", "confirmed", "missing_reservation"])
def test_late_presend_failure_never_writes_changed_reservation(monkeypatch, tmp_path: Path, capsys, change) -> None:
    from src.application.multi_tick import opend_guard

    expected = []

    def fail(**kwargs):
        path = opend_guard.opend_alert_rl_path(tmp_path)
        key = "project::OPEND_LOGIN_ACTION_REQUIRED"
        if change == "new_incident":
            opend_guard.record_opend_recovery(tmp_path)
            assert opend_guard.should_send_opend_alert(tmp_path, "OPEND_LOGIN_INVALID")
        else:
            state = json.loads(path.read_text())
            if change == "confirmed":
                state["last_delivery_status_by_error"][key] = "delivery_confirmed"
            else:
                state["last_sent_utc_by_error"].pop(key)
            path.write_text(json.dumps(state))
        expected.append(path.read_bytes())
        monkeypatch.setattr(opend_guard, "write_json", lambda *args: pytest.fail("CAS mismatch must not write"))
        raise system_alerts.SystemAlertPreSendFailure("late fixture")

    monkeypatch.setattr(opend_guard, "report_system_failure", fail)
    assert not opend_guard.send_opend_alert(
        tmp_path, _cfg(), error_code="OPEND_LOGIN_INVALID", message_text="invalid", skip_consecutive_gate=True,
    )
    assert opend_guard.opend_alert_rl_path(tmp_path).read_bytes() == expected[0]
    err = capsys.readouterr().err
    assert "<3>OPEND_ALERT_INFRA_FAILED" in err
    assert "<3>OPEND_ALERT_RELEASE_FAILED" not in err



@pytest.mark.parametrize("fault", ["lock", "write"])
def test_presend_release_failure_is_conservative(monkeypatch, tmp_path: Path, capsys, fault) -> None:
    from contextlib import contextmanager
    from src.application.multi_tick import opend_guard

    before = []

    def fail_io(*args):
        raise OSError("isolated release failure")

    @contextmanager
    def fail_lock(*args):
        raise OSError("isolated release lock failure")
        yield

    def fail(**kwargs):
        before.append(opend_guard.opend_alert_rl_path(tmp_path).read_bytes())
        if fault == "lock":
            monkeypatch.setattr(opend_guard, "_alert_state_lock", fail_lock)
        else:
            monkeypatch.setattr(opend_guard, "write_json", fail_io)
        raise system_alerts.SystemAlertPreSendFailure("fixture")

    monkeypatch.setattr(opend_guard, "report_system_failure", fail)
    assert not opend_guard.send_opend_alert(
        tmp_path, _cfg(), error_code="OPEND_LOGIN_INVALID", message_text="invalid", skip_consecutive_gate=True,
    )
    assert opend_guard.opend_alert_rl_path(tmp_path).read_bytes() == before[0]
    err = capsys.readouterr().err
    assert "<3>OPEND_ALERT_INFRA_FAILED" in err
    assert "<3>OPEND_ALERT_RELEASE_FAILED" in err



@pytest.mark.parametrize("fault", [
    "oserror", "invalid_json", "null", "array", "string", "sent_array", "statuses_array",
])
def test_presend_release_real_loader_failure_never_writes(monkeypatch, tmp_path: Path, capsys, fault) -> None:
    from src.application.multi_tick import opend_guard
    from src.infrastructure.io_utils import read_json

    path = opend_guard.opend_alert_rl_path(tmp_path)
    original_read_text = Path.read_text
    before = []
    reads = []
    assert opend_guard.read_json is read_json

    def faulty_read_text(self, *args, **kwargs):
        if self != path:
            return original_read_text(self, *args, **kwargs)
        reads.append(self)
        if fault == "oserror":
            raise OSError("isolated underlying read failure")
        if fault == "invalid_json":
            return "{broken"
        if fault == "sent_array":
            return '{"last_sent_utc_by_error": []}'
        if fault == "statuses_array":
            return '{"last_delivery_status_by_error": []}'
        return {"null": "null", "array": "[]", "string": '"invalid state"'}[fault]

    def fail(**kwargs):
        before.append(path.read_bytes())
        monkeypatch.setattr(Path, "read_text", faulty_read_text)
        monkeypatch.setattr(opend_guard, "write_json", lambda *args: pytest.fail("unreadable release must not write"))
        raise system_alerts.SystemAlertPreSendFailure("fixture")

    monkeypatch.setattr(opend_guard, "report_system_failure", fail)
    assert not opend_guard.send_opend_alert(
        tmp_path, _cfg(), error_code="OPEND_LOGIN_INVALID", message_text="invalid", skip_consecutive_gate=True,
    )
    assert reads == [path]
    assert path.read_bytes() == before[0]
    err = capsys.readouterr().err
    assert "<3>OPEND_ALERT_INFRA_FAILED" in err
    assert "<3>OPEND_ALERT_RELEASE_FAILED" in err


def test_overlapping_presend_failure_releases_only_after_owner_returns(monkeypatch, tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from src.application.multi_tick import opend_guard

    entered, finish = Event(), Event()
    calls = []

    def report(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            entered.set()
            assert finish.wait(5), "test did not release owner"
            raise system_alerts.SystemAlertPreSendFailure("fixture")
        return "confirmed"

    monkeypatch.setattr(opend_guard, "report_system_failure", report)
    fields = dict(base=tmp_path, cfg=_cfg(opend_alert_burst_max=1), error_code="OPEND_LOGIN_INVALID",
                  message_text="invalid", skip_consecutive_gate=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(opend_guard.send_opend_alert, **fields)
        try:
            assert entered.wait(5), "owner did not enter"
            assert not opend_guard.send_opend_alert(**fields)
            assert len(calls) == 1
        finally:
            finish.set()
        assert pending.result(timeout=5) is False
    assert opend_guard.send_opend_alert(**fields)
    assert not opend_guard.send_opend_alert(**fields)
    assert len(calls) == 2



def _adapter(send_fn):
    """A clawbot delivery-adapter selector; asserts the guard picks that provider."""

    def fake_select(provider):  # type: ignore[no-untyped-def]
        assert provider == "wechat_clawbot"
        return SimpleNamespace(send_fn=send_fn, normalize_fn=lambda **_: {}, failure_stage="send_wechat_clawbot_message")

    return fake_select


def _cfg(**overrides) -> dict:
    """Notification config with the clawbot provider/target these tests share."""
    return {"notifications": {"enabled": True, "provider": "wechat_clawbot", "target": "test_target", **overrides}}


def test_watchdog_error_code_mapping() -> None:
    import src.infrastructure.opend_watchdog as w

    c, _ = w.classify_watchdog_result(None, 'OpenD port not open: 127.0.0.1:11111')
    assert c == 'OPEND_PORT_CLOSED'

    c, _ = w.classify_watchdog_result({'program_status_type': 'INITING'}, None)
    assert c == 'OPEND_NOT_READY'

    c, _ = w.classify_watchdog_result({'program_status_type': 'READY', 'qot_logined': False}, None)
    assert c == 'OPEND_QOT_NOT_LOGINED'

    c, _ = w.classify_watchdog_result(None, 'ret=-1 err=请求频率太高，请稍后再试')
    assert c == 'OPEND_RATE_LIMIT'

    c, _ = w.classify_watchdog_result(None, 'OpenD waiting phone verification code')
    assert c == 'OPEND_NEEDS_PHONE_VERIFY'

    c, _ = w.classify_watchdog_result(None, 'something weird')
    assert c == 'OPEND_API_ERROR'


def _watchdog_quote_responses(monkeypatch, responses):
    from src.infrastructure import futu_gateway, opend_watchdog

    pending = list(responses)
    contexts = []

    class Context:
        closed = 0

        def get_global_state(self):
            value = pending.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        def close(self):
            self.closed += 1

    def build(**_kwargs):
        context = Context()
        contexts.append(context)
        return context

    monkeypatch.setattr(futu_gateway, "build_futu_quote_context", build)
    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_args: True)
    monkeypatch.setattr(opend_watchdog, "try_start_opend", lambda: pytest.fail("unexpected service start"))
    return contexts, pending


@pytest.mark.parametrize("capability,qot,trd,expected", [
    ("quote", False, True, "OPEND_QOT_NOT_LOGINED"),
    ("both", False, True, "OPEND_QOT_NOT_LOGINED"),
    ("quote", False, False, "OPEND_QOT_NOT_LOGINED"),
    ("both", False, False, "OPEND_QOT_NOT_LOGINED"),
    ("both", True, False, "OPEND_TRD_NOT_LOGINED"),
    ("quote", True, False, None),
    ("both", True, True, None),
])
def test_watchdog_classifies_real_unlogged_state_text(monkeypatch, capability, qot, trd, expected):
    from src.infrastructure import opend_watchdog as w

    state = {"program_status_type": "READY", "qot_logined": qot, "trd_logined": trd}
    contexts, pending = _watchdog_quote_responses(monkeypatch, [(0, state)])
    payload = w.run_watchdog_check(required_capability=capability).to_payload()
    assert payload["error_code"] == expected
    assert payload["ok"] is (expected is None)
    assert payload["state"] == state
    assert payload["action_taken"] is None
    assert not pending and [context.closed for context in contexts] == [1]
    assert w.Health(ok=payload["ok"], ports_open=True, state=state,
                    error=payload["error"]).to_payload()["error_code"] == expected


@pytest.mark.parametrize("message,expected,action", [
    ("quote not logged in: {'trd_logined': True}", "OPEND_QOT_NOT_LOGINED", None),
    ("trade not logged in: {'qot_logined': True}", "OPEND_TRD_NOT_LOGINED", None),
    ("quote not logged in: phone verification", "OPEND_NEEDS_PHONE_VERIFY", "fail_fast_phone_verify"),
    ("trade not logged in: 需要手机验证码", "OPEND_NEEDS_PHONE_VERIFY", "fail_fast_phone_verify"),
    ("quote not logged in: 需要图形验证码", "OPEND_NEEDS_PIC_VERIFY", "fail_fast_pic_verify"),
    ("登录密码被修改,已退出登录", "OPEND_LOGIN_INVALID", "fail_fast_login_invalid"),
    ("quote not logged in: rate limit", "OPEND_RATE_LIMIT", "no_retry_rate_limit"),
])
@pytest.mark.parametrize("raised", [False, True])
def test_watchdog_provider_login_evidence(monkeypatch, message, expected, action, raised):
    from src.infrastructure import opend_watchdog as w

    response = RuntimeError(message) if raised else (-1, message)
    contexts, pending = _watchdog_quote_responses(monkeypatch, [response])
    payload = w.run_watchdog_check().to_payload()
    assert payload["error_code"] == expected
    assert payload["action_taken"] == action
    assert payload["ok"] is False
    assert not pending and [context.closed for context in contexts] == [1]


@pytest.mark.parametrize("message,expected", [
    ("not logged in", "OPEND_API_ERROR"),
    ("not login", "OPEND_API_ERROR"),
    ("quote not logged in", "OPEND_QOT_NOT_LOGINED"),
    ("trade not logged in", "OPEND_TRD_NOT_LOGINED"),
])
@pytest.mark.parametrize("suffix", ["", ": socket timeout", ": disconnected"])
def test_watchdog_login_absence_does_not_add_probe_retry(monkeypatch, message, expected, suffix):
    from src.infrastructure import opend_watchdog as w

    contexts, pending = _watchdog_quote_responses(monkeypatch, [(-1, message + suffix)])
    state, error, action = w.get_global_state("synthetic.invalid", 1, retry_once=True, ensure=True)
    assert state is None and action is None
    assert w.classify_watchdog_result(state, error)[0] == expected
    assert not pending and [context.closed for context in contexts] == [1]


@pytest.mark.parametrize("recovered", [False, True])
def test_watchdog_transport_still_retries_once_and_closes(monkeypatch, recovered):
    from src.infrastructure import opend_watchdog as w

    ready = {"program_status_type": "READY", "qot_logined": True, "trd_logined": True}
    contexts, pending = _watchdog_quote_responses(monkeypatch, [
        ConnectionError("connection refused"), (0, ready) if recovered else ConnectionError("connection refused"),
    ])
    monkeypatch.setattr(w, "wait_fetch_control", lambda _seconds, **_kwargs: None)
    st, err, action = w.get_global_state("127.0.0.1", 11111, retry_once=True)
    assert (st is not None) is recovered
    assert action == ("retry_once" if recovered else "retry_once_failed")
    if not recovered:
        assert w.classify_watchdog_result(st, err)[0] == "OPEND_PORT_CLOSED"
    assert not pending and [context.closed for context in contexts] == [1, 1]

    # run_watchdog_check(retry_enabled=False) stays strictly single-probe on disconnect;
    # retry_enabled=True retries within the unified readiness/disconnect retry budget.
    contexts2, pending2 = _watchdog_quote_responses(monkeypatch, [ConnectionError("connection refused")])
    payload_single = w.run_watchdog_check(retry_enabled=False).to_payload()
    assert payload_single["ok"] is False
    assert payload_single["error_code"] == "OPEND_PORT_CLOSED"
    assert payload_single["retrycount"] is None
    assert not pending2 and [ctx.closed for ctx in contexts2] == [1]

    contexts3, pending3 = _watchdog_quote_responses(monkeypatch, [
        ConnectionError("connection refused"),
        (0, ready) if recovered else ConnectionError("connection refused"),
        *(([] if recovered else [ConnectionError("connection refused")])),
    ])
    payload_retry = w.run_watchdog_check(retry_enabled=True).to_payload()
    assert payload_retry["ok"] is recovered
    assert payload_retry["error_code"] == (None if recovered else "OPEND_PORT_CLOSED")
    assert payload_retry["action_taken"] == ("readiness_retry_recovered" if recovered else "readiness_retry_exhausted")
    assert payload_retry["retrycount"] == (1 if recovered else 2)
    assert not pending3 and [ctx.closed for ctx in contexts3] == ([1, 1] if recovered else [1, 1, 1])


def test_opend_alert_rate_limit(tmp_path: Path) -> None:
    from src.application.multi_tick.opend_guard import should_send_opend_alert

    base = Path(tmp_path)

    # First send for a code should pass.
    assert should_send_opend_alert(base, 'OPEND_RATE_LIMIT', cooldown_sec=600) is True
    # Immediate second send for same code should be blocked.
    assert should_send_opend_alert(base, 'OPEND_RATE_LIMIT', cooldown_sec=600) is False
    # Different code should still pass.
    assert should_send_opend_alert(base, 'OPEND_NOT_READY', cooldown_sec=600) is True


def test_opend_alert_is_latched_until_recovery(tmp_path: Path) -> None:
    from src.application.multi_tick import opend_guard

    base = Path(tmp_path)

    assert opend_guard.should_send_opend_alert(base, 'OPEND_RATE_LIMIT', cooldown_sec=60) is True
    # A stale cooldown must not reopen the same incident.
    state_path = opend_guard.opend_alert_rl_path(base)
    state = opend_guard.read_json(state_path, {})
    state['last_sent_utc_by_error']['project::OPEND_RATE_LIMIT'] = '2020-01-01T00:00:00+00:00'
    opend_guard.write_json(state_path, state)
    assert opend_guard.should_send_opend_alert(base, 'OPEND_RATE_LIMIT', cooldown_sec=60) is False

    opend_guard.record_opend_recovery(base)
    assert opend_guard.should_send_opend_alert(base, 'OPEND_RATE_LIMIT', cooldown_sec=60) is True


def test_opend_alert_family_dedupe_and_burst_limit(tmp_path: Path) -> None:
    from src.application.multi_tick.opend_guard import should_send_opend_alert

    base = Path(tmp_path)

    # Same unhealthy family should dedupe even if concrete error code differs.
    assert should_send_opend_alert(base, 'OPEND_NOT_READY', cooldown_sec=600) is True
    assert should_send_opend_alert(base, 'OPEND_API_ERROR', cooldown_sec=600) is False

    # Burst limit should cap project-level alert storms.
    assert should_send_opend_alert(base, 'OPEND_RATE_LIMIT', cooldown_sec=1, burst_window_sec=600, burst_max=2) is True
    assert should_send_opend_alert(base, 'OPEND_NEEDS_PHONE_VERIFY', cooldown_sec=1, burst_window_sec=600, burst_max=2) is False


@pytest.mark.parametrize("error_code,handling", [
    ("OPEND_RATE_LIMIT", "数据请求受限，请稍后重试"),
    ("OPEND_QOT_NOT_LOGINED", "OpenD 行情未登录，请登录后重试"),
    ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录，请登录后重试"),
])
def test_opend_alert_routes_wechat_clawbot_through_delivery_adapter(monkeypatch, tmp_path: Path, error_code, handling) -> None:
    from src.application.multi_tick import opend_guard

    captured: dict[str, object] = {}

    def fake_send(**kwargs):  # type: ignore[no-untyped-def]
        captured.update(kwargs)
        return {"ok": True, "command_ok": True, "delivery_confirmed": True, "message_id": "msg_1"}

    def fake_select(provider):  # type: ignore[no-untyped-def]
        captured["provider"] = provider
        return SimpleNamespace(send_fn=fake_send, normalize_fn=lambda **_: {}, failure_stage="send_wechat_clawbot_message")

    monkeypatch.setattr(system_alerts, "select_notification_delivery_adapter", fake_select)
    monkeypatch.setattr(opend_guard, "utc_now", lambda: "2026-07-21T08:30:00+00:00")

    base = Path(tmp_path)
    cfg = {"notifications": {"enabled": True, "channel": "wechat_clawbot", "target": "clawbot:test", "opend_alert_after_consecutive_failures": 1}}
    ok = opend_guard.send_opend_alert(
        base,
        cfg,
        error_code=error_code,
        message_text="rate limited\n  - retry exhausted",
        detail="first line\n    - nested detail",
    )

    assert ok is True
    assert captured["provider"] == "wechat_clawbot"
    assert captured["channel"] == "wechat_clawbot"
    assert captured["target"] == "clawbot:test"
    message = str(captured["message"])
    assert message.startswith("# OM · 系统通知 · OpenD")
    assert "状态｜❌ 不可用" in message
    assert "时间｜2026-07-21 16:30:00 北京时间" in message
    assert "影响｜本轮行情与交易数据可能不完整" in message
    assert f"处理｜{handling}" in message
    assert "诊断｜" not in message
    assert "详情｜" not in message
    assert_mobile_flat_markdown(message)


def test_send_opend_alert_no_send_does_not_consume_rate_limit(monkeypatch, tmp_path: Path) -> None:
    from src.application.multi_tick import opend_guard

    calls: list[dict[str, object]] = []

    def fake_send(**kwargs):  # type: ignore[no-untyped-def]
        calls.append(dict(kwargs))
        return {"ok": True, "command_ok": True, "delivery_confirmed": True, "message_id": "msg_1"}

    fake_select = _adapter(fake_send)

    monkeypatch.setattr(system_alerts, "select_notification_delivery_adapter", fake_select)

    base = Path(tmp_path)
    cfg = _cfg(opend_alert_cooldown_sec=600)

    dry_run = opend_guard.send_opend_alert(
        base,
        cfg,
        error_code="OPEND_NEEDS_PHONE_VERIFY",
        message_text="needs phone",
        no_send=True,
        skip_consecutive_gate=True,
    )
    assert dry_run is False
    assert calls == []
    assert not opend_guard.opend_alert_rl_path(base).exists()

    sent = opend_guard.send_opend_alert(
        base,
        cfg,
        error_code="OPEND_NEEDS_PHONE_VERIFY",
        message_text="needs phone",
        skip_consecutive_gate=True,
    )
    assert sent is True
    assert len(calls) == 1


def test_send_opend_alert_failed_send_reserves_incident_attempt(monkeypatch, tmp_path: Path) -> None:
    from src.application.multi_tick import opend_guard

    calls: list[dict[str, object]] = []
    send_results: list[dict[str, object]] = [
        {"ok": False, "command_ok": False, "delivery_confirmed": False},
        {"ok": True, "command_ok": True, "delivery_confirmed": True, "message_id": "msg_2"},
    ]

    def fake_send(**kwargs):  # type: ignore[no-untyped-def]
        calls.append(dict(kwargs))
        return send_results.pop(0)

    fake_select = _adapter(fake_send)

    monkeypatch.setattr(system_alerts, "select_notification_delivery_adapter", fake_select)

    base = Path(tmp_path)
    cfg = _cfg(opend_alert_cooldown_sec=600)

    failed = opend_guard.send_opend_alert(
        base,
        cfg,
        error_code="OPEND_NEEDS_PHONE_VERIFY",
        message_text="needs phone",
        skip_consecutive_gate=True,
    )
    assert failed is False
    assert len(calls) == 1
    assert opend_guard.opend_alert_rl_path(base).exists()
    alert_state = json.loads(opend_guard.opend_alert_rl_path(base).read_text())
    assert alert_state["last_delivery_status_by_error"]["project::OPEND_LOGIN_ACTION_REQUIRED"] == "delivery_unknown"
    assert opend_guard.send_opend_alert(
        base, cfg, error_code="OPEND_LOGIN_INVALID", message_text="invalid login",
        skip_consecutive_gate=True,
    ) is False
    assert len(calls) == 1

    opend_guard.send_opend_recovery_notice(base, cfg, no_send=True)
    sent = opend_guard.send_opend_alert(
        base,
        cfg,
        error_code="OPEND_NEEDS_PHONE_VERIFY",
        message_text="needs phone",
        skip_consecutive_gate=True,
    )
    assert sent is True
    assert len(calls) == 2
    alert_state = json.loads(opend_guard.opend_alert_rl_path(base).read_text())
    assert alert_state["last_delivery_status_by_error"]["project::OPEND_LOGIN_ACTION_REQUIRED"] == "delivery_confirmed"

    blocked = opend_guard.send_opend_alert(
        base,
        cfg,
        error_code="OPEND_NEEDS_PHONE_VERIFY",
        message_text="needs phone",
        skip_consecutive_gate=True,
    )
    assert blocked is False
    assert len(calls) == 2


def test_opend_watchdog_uses_system_incident_for_repeat_and_recovery(monkeypatch, tmp_path: Path) -> None:
    from src.application.multi_tick import opend_guard

    sends: list[dict[str, object]] = []
    monkeypatch.setattr(system_alerts, "select_notification_delivery_adapter", _adapter(
        lambda **kwargs: sends.append(kwargs) or {"delivery_confirmed": True},
    ))
    cfg = _cfg(opend_alert_after_consecutive_failures=1)
    fields = dict(base=tmp_path, cfg=cfg, error_code="OPEND_LOGIN_INVALID",
                  message_text="login invalid")
    assert opend_guard.send_opend_alert(**fields)
    assert not opend_guard.send_opend_alert(**fields)
    assert len(sends) == 1
    state_path = tmp_path / "output_shared/state/system_alerts.json"
    first = next(iter(json.loads(state_path.read_text()).values()))
    assert first["failure_code"] == "OPEND_LOGIN_ACTION_REQUIRED"
    assert first["stage"] == "watchdog"
    assert first["status"] == "failed"
    assert sends[0]["idempotency_key"].startswith("om-")

    assert opend_guard.send_opend_recovery_notice(tmp_path, cfg)
    assert not opend_guard.send_opend_recovery_notice(tmp_path, cfg)
    assert next(iter(json.loads(state_path.read_text()).values()))["status"] == "recovered"
    assert len(sends) == 2
    assert opend_guard.send_opend_alert(**fields)
    assert len(sends) == 3
    assert sends[0]["idempotency_key"] != sends[2]["idempotency_key"]


def test_opend_alert_state_failure_emits_error_without_provider_send(monkeypatch, tmp_path: Path, capsys) -> None:
    from src.application.multi_tick import opend_guard

    path = tmp_path / "output_shared/state/system_alerts.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken")
    monkeypatch.setattr(system_alerts, "select_notification_delivery_adapter", lambda _provider: (_ for _ in ()).throw(AssertionError("provider must not send")))
    assert not opend_guard.send_opend_alert(
        tmp_path, _cfg(), error_code="OPEND_LOGIN_INVALID", message_text="invalid",
        skip_consecutive_gate=True,
    )
    assert "<3>OPEND_ALERT_INFRA_FAILED" in capsys.readouterr().err


def test_opend_recovery_notice_after_unconfigured_failure_uses_system_state(monkeypatch, tmp_path: Path) -> None:
    from src.application.multi_tick import opend_guard

    sends: list[dict[str, object]] = []
    monkeypatch.setattr(system_alerts, "select_notification_delivery_adapter", _adapter(
        lambda **kwargs: sends.append(kwargs) or {"delivery_confirmed": True},
    ))
    unconfigured = {"notifications": {"enabled": True, "opend_alert_after_consecutive_failures": 1}}
    assert not opend_guard.send_opend_alert(
        tmp_path, unconfigured, error_code="OPEND_RATE_LIMIT", message_text="rate limited",
    )
    incident = next(iter(json.loads((tmp_path / "output_shared/state/system_alerts.json").read_text()).values()))
    assert incident["delivery"] == "journal"
    assert system_alerts.system_alert_delivery_status(tmp_path)["status"] == "degraded"
    configured = _cfg(opend_alert_after_consecutive_failures=1)
    assert opend_guard.send_opend_recovery_notice(tmp_path, configured)
    assert not opend_guard.send_opend_recovery_notice(tmp_path, configured)
    assert len(sends) == 1
    state = json.loads((tmp_path / "output_shared/state/system_alerts.json").read_text())
    assert next(iter(state.values()))["status"] == "recovered"


def test_late_delivery_confirmation_does_not_mark_new_incident(monkeypatch, tmp_path: Path) -> None:
    import src.application.multi_tick.opend_guard as opend_guard

    def confirm_after_new_incident(base: Path, cfg: dict, message: str, key: str) -> dict:
        del cfg, message, key
        opend_guard.record_opend_recovery(base)
        assert opend_guard.should_send_opend_alert(base, "OPEND_LOGIN_INVALID") is True
        path = base / "output_shared/state/system_alerts.json"
        state = json.loads(path.read_text())
        incident = next(iter(state.values()))
        incident["reserved_at"] = "2026-01-01T00:00:00+00:00"
        path.write_text(json.dumps(state))
        return {"delivery_confirmed": True, "provider": "wechat_clawbot",
                "fallback_used": False, "attempted": True}

    monkeypatch.setattr(system_alerts, "_send", confirm_after_new_incident)
    base = Path(tmp_path)
    assert opend_guard.send_opend_alert(
        base, _cfg(), error_code="OPEND_NEEDS_PHONE_VERIFY", message_text="needs phone",
        skip_consecutive_gate=True,
    ) is True
    state = json.loads(opend_guard.opend_alert_rl_path(base).read_text())
    assert state["last_delivery_status_by_error"]["project::OPEND_LOGIN_ACTION_REQUIRED"] == "delivery_unknown"


def test_port_retry_loop_recovers_within_window(monkeypatch) -> None:
    """Port recovers after 2 closed checks → retry loop returns True."""
    import src.infrastructure.opend_watchdog as w

    call_count = {"n": 0}

    def fake_port_open(host, port, timeout=0.8):
        call_count["n"] += 1
        # First two calls return False; from 3rd onwards True.
        return call_count["n"] >= 3

    monkeypatch.setattr(w, "port_open", fake_port_open)
    monkeypatch.setattr(w, "try_start_opend", lambda: (True, "started"))
    monkeypatch.setattr(w.time, "sleep", lambda _s: None)

    h = w.Health(ok=False, ports_open=False)
    recovered = w._port_retry_loop(
        h,
        "127.0.0.1",
        11111,
        ensure=True,
        retry_interval_sec=0.01,
        retry_timeout_sec=10.0,
        success_threshold=2,
    )

    assert recovered is True
    assert h.recoveredts is not None
    assert h.startedbywatchdog is True
    assert h.retrycount is not None and h.retrycount >= 2
    assert h.firstfailts is not None
    assert h.retryelapsedms is not None


def test_port_retry_loop_exhausts_window(monkeypatch) -> None:
    """Port never opens → retry loop returns False after timeout."""
    import src.infrastructure.opend_watchdog as w

    monkeypatch.setattr(w, "port_open", lambda *_a, **_k: False)
    monkeypatch.setattr(w, "try_start_opend", lambda: (False, "failed"))

    # Use a very short timeout so the test completes instantly.
    sleep_calls = {"n": 0}

    def fake_sleep(s):
        sleep_calls["n"] += 1

    monkeypatch.setattr(w.time, "sleep", fake_sleep)

    # Patch time.time to simulate fast-forward: after initial call, advance
    # past the deadline immediately.
    _t = [0.0]

    def fake_time():
        v = _t[0]
        _t[0] += 5.0  # advance 5 seconds per call
        return v

    monkeypatch.setattr(w.time, "time", fake_time)

    h = w.Health(ok=False, ports_open=False)
    recovered = w._port_retry_loop(
        h,
        "127.0.0.1",
        11111,
        ensure=False,
        retry_interval_sec=3.0,
        retry_timeout_sec=10.0,
        success_threshold=2,
    )

    assert recovered is False
    assert h.recoveredts is None
    assert h.retryelapsedms is not None
    assert h.firstfailts is not None


def test_port_retry_loop_no_start_when_ensure_false(monkeypatch) -> None:
    """With ensure=False, try_start_opend must not be called."""
    import src.infrastructure.opend_watchdog as w

    start_called = {"n": 0}

    def fake_start():
        start_called["n"] += 1
        return (True, "started")

    monkeypatch.setattr(w, "try_start_opend", fake_start)
    monkeypatch.setattr(w, "port_open", lambda *_a, **_k: True)
    monkeypatch.setattr(w.time, "sleep", lambda _s: None)

    h = w.Health(ok=False, ports_open=False)
    w._port_retry_loop(
        h,
        "127.0.0.1",
        11111,
        ensure=False,
        retry_interval_sec=0.01,
        retry_timeout_sec=5.0,
        success_threshold=1,
    )

    assert start_called["n"] == 0
    assert h.startedbywatchdog is None


def test_record_opend_failure_increments_count(tmp_path: Path) -> None:
    from src.application.multi_tick.opend_guard import record_opend_failure, record_opend_recovery

    base = Path(tmp_path)

    assert record_opend_failure(base) == 1
    assert record_opend_failure(base) == 2
    assert record_opend_failure(base) == 3

    # Recovery should return the previous count and reset to 0.
    prev = record_opend_recovery(base)
    assert prev == 3

    # After recovery the count is 0; recovery again returns 0.
    assert record_opend_recovery(base) == 0

    # Failures restart from 1.
    assert record_opend_failure(base) == 1


def test_record_opend_recovery_on_clean_state(tmp_path: Path) -> None:
    """record_opend_recovery on a fresh base returns 0 without error."""
    from src.application.multi_tick.opend_guard import record_opend_recovery

    assert record_opend_recovery(Path(tmp_path)) == 0


def test_consecutive_threshold_gates_alert(tmp_path: Path) -> None:
    """send_opend_alert is suppressed until consecutive_threshold is reached."""
    from src.application.multi_tick import opend_guard
    import unittest.mock as mock

    calls: list[str] = []

    def fake_send(**kwargs):  # type: ignore[no-untyped-def]
        calls.append("send")
        return {"ok": True, "command_ok": True, "delivery_confirmed": True, "message_id": "msg_1"}

    fake_select = _adapter(fake_send)

    base = Path(tmp_path)
    cfg = _cfg(opend_alert_after_consecutive_failures=3, opend_alert_cooldown_sec=1)

    with (
            mock.patch.object(system_alerts, "select_notification_delivery_adapter", fake_select),
        mock.patch.object(opend_guard, "utc_now", lambda: "2026-07-21T08:30:00+00:00"),
    ):
        # First two calls should be gated (below threshold).
        r1 = opend_guard.send_opend_alert(base, cfg, error_code="OPEND_PORT_CLOSED", message_text="test")
        assert r1 is False, "should be gated at count=1"
        r2 = opend_guard.send_opend_alert(base, cfg, error_code="OPEND_PORT_CLOSED", message_text="test")
        assert r2 is False, "should be gated at count=2"
        # Third call reaches threshold.
        r3 = opend_guard.send_opend_alert(base, cfg, error_code="OPEND_PORT_CLOSED", message_text="test")
        assert r3 is True, "should pass threshold at count=3"
        assert calls == ["send"]


def test_consecutive_threshold_skip_gate_sends_immediately(tmp_path: Path) -> None:
    """skip_consecutive_gate=True bypasses the consecutive failure check."""
    from src.application.multi_tick import opend_guard
    import unittest.mock as mock

    calls: list[str] = []

    def fake_send(**kwargs):  # type: ignore[no-untyped-def]
        calls.append("send")
        return {"ok": True, "command_ok": True, "delivery_confirmed": True, "message_id": "msg_1"}

    fake_select = _adapter(fake_send)

    base = Path(tmp_path)
    cfg = _cfg(opend_alert_after_consecutive_failures=3, opend_alert_cooldown_sec=1)
    with (
            mock.patch.object(system_alerts, "select_notification_delivery_adapter", fake_select),
        mock.patch.object(opend_guard, "utc_now", lambda: "2026-07-21T08:30:00+00:00"),
    ):
        r = opend_guard.send_opend_alert(
            base, cfg,
            error_code="OPEND_NEEDS_PHONE_VERIFY",
            message_text="needs phone",
            skip_consecutive_gate=True,
        )
    assert r is True
    assert calls == ["send"]


def test_send_opend_recovery_notice_after_threshold_failures(tmp_path: Path) -> None:
    """Recovery notice is sent only when prev_count >= threshold."""
    from src.application.multi_tick import opend_guard
    import unittest.mock as mock

    calls: list[dict[str, object]] = []

    def fake_send(**kwargs):  # type: ignore[no-untyped-def]
        calls.append(dict(kwargs))
        return {"ok": True, "command_ok": True, "delivery_confirmed": True, "message_id": "msg_1"}

    fake_select = _adapter(fake_send)

    base = Path(tmp_path)
    cfg = _cfg(opend_alert_after_consecutive_failures=3, opend_alert_send_recovery_notice=True)

    with (
            mock.patch.object(system_alerts, "select_notification_delivery_adapter", fake_select),
        mock.patch.object(opend_guard, "utc_now", lambda: "2026-07-21T08:30:00+00:00"),
    ):
        # No failures recorded yet; recovery notice should NOT be sent.
        r = opend_guard.send_opend_recovery_notice(base, cfg)
        assert r is False
        assert calls == []

        # Record 3 failures (reach threshold).
        for _ in range(3):
            opend_guard.record_opend_failure(base)

        # Now recovery notice should be sent.
        r = opend_guard.send_opend_recovery_notice(base, cfg)
        assert r is True
        assert len(calls) == 1
        # Message should indicate recovery.
        sent_msg = str(calls[0]["message"])
        assert sent_msg.startswith("# OM · 系统通知 · OpenD")
        assert "状态｜✅ 已恢复" in sent_msg
        assert "时间｜2026-07-21 16:30:00 北京时间" in sent_msg
        assert "结果｜数据连接已恢复，将在下次扫描时更新结果" in sent_msg
        assert_mobile_flat_markdown(sent_msg)

        # Counter reset: second recovery sends nothing.
        r = opend_guard.send_opend_recovery_notice(base, cfg)
        assert r is False
        assert len(calls) == 1


def test_send_opend_recovery_notice_disabled_by_config(tmp_path: Path) -> None:
    """Recovery notice is suppressed when opend_alert_send_recovery_notice is false."""
    from src.application.multi_tick import opend_guard
    import unittest.mock as mock

    base = Path(tmp_path)
    cfg = _cfg(opend_alert_send_recovery_notice=False)
    for _ in range(5):
        opend_guard.record_opend_failure(base)

    calls: list[object] = []
    with mock.patch.object(system_alerts, "select_notification_delivery_adapter", lambda *_: calls.append("select")):
        r = opend_guard.send_opend_recovery_notice(base, cfg)
    assert r is False
    assert calls == []
