"""Unit and integration tests for OpenD transient readiness retry and per-account broker isolation."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from domain.domain.engine.decision_engine import build_opend_unhealthy_execution_plan
from domain.storage.repositories import state_repo
from src.application import incidents, multi_account_tick, system_alerts, tick_cron
from src.application.multi_tick import opend_guard
from src.application.multi_tick.misc import AccountResult
from src.application.multi_tick_watchdog import required_opend_probes, run_multi_tick_watchdog
from src.application.plugin_runtime import PluginUnavailableError
from src.application.tick_account_execution import TickAccountExecutionOutcome
from src.application.tick_brief_preparation import TickBriefPreparation
from src.application.tick_guard_flow import TickGuardRequest, run_tick_guard_flow
from src.application.tick_notification_flow import TickNotificationOutcome
from src.infrastructure import futu_gateway, opend_watchdog


def _dual_account_cfg(*, include_quote: bool = True, alert_threshold: int = 1) -> dict:
    symbols = (
        [{"symbol": "NVDA", "broker": "US", "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111}}]
        if include_quote
        else []
    )
    return {
        "market_data": {"provider": "opend" if include_quote else "fixture"},
        "accounts": ["lx", "sy"],
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "111111", "host": "127.0.0.1", "port": 11111, "trd_env": "REAL"}},
            "sy": {"type": "futu", "futu": {"account_id": "222222", "host": "127.0.0.1", "port": 11112, "trd_env": "REAL"}},
        },
        "portfolio": {"source": "auto"},
        "symbols": symbols,
        "schedule": {
            "timezone": "America/New_York",
            "beijing_timezone": "Asia/Shanghai",
            "run_window": {"start": "09:30", "end": "16:00", "breaks": []},
        },
        "notifications": {
            "enabled": True,
            "provider": "wechat_clawbot",
            "target": "test_target",
            "opend_alert_after_consecutive_failures": alert_threshold,
            "opend_alert_send_recovery_notice": True,
        },
    }


def _patch_quote_contexts(monkeypatch, responses: list[object]):
    pending = list(responses)
    contexts = []

    class _Context:
        closed = 0

        def get_global_state(self):
            value = pending.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        def close(self):
            self.closed += 1

    def _build(**_kwargs):
        ctx = _Context()
        contexts.append(ctx)
        return ctx

    monkeypatch.setattr(futu_gateway, "build_futu_quote_context", _build)
    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)
    monkeypatch.setattr(opend_watchdog, "try_start_opend", lambda **_k: pytest.fail("unexpected OpenD start"))
    return contexts, pending


def _patch_broker_gateways(monkeypatch, outcomes: list[object]):
    pending = list(outcomes)
    gateways = []

    class _Gateway:
        closed = 0

        def close(self):
            self.closed += 1

    def _build(**_kwargs):
        outcome = pending.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        gw = _Gateway()
        gateways.append(gw)
        return gw

    monkeypatch.setattr(futu_gateway, "build_ready_futu_broker_gateway", _build)
    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)
    monkeypatch.setattr(opend_watchdog, "try_start_opend", lambda **_k: pytest.fail("unexpected OpenD start"))
    return gateways, pending


@pytest.mark.parametrize(
    "capability,transient_state",
    [
        ("both", {"program_status_type": "READY", "qot_logined": True, "trd_logined": False}),
        ("both", {"program_status_type": "READY", "qot_logined": False, "trd_logined": True}),
        ("both", {"program_status_type": "INITING", "qot_logined": True, "trd_logined": True}),
        ("quote", {"program_status_type": "READY", "qot_logined": False, "trd_logined": True}),
        ("quote", {"program_status_type": "INITING", "qot_logined": True, "trd_logined": True}),
    ],
)
def test_watchdog_quote_and_both_transient_readiness_recovers_on_retry(
    monkeypatch, capability: str, transient_state: dict
) -> None:
    ready = {"program_status_type": "READY", "qot_logined": True, "trd_logined": True}
    contexts, pending = _patch_quote_contexts(monkeypatch, [(0, transient_state), (0, ready)])
    sleeps: list[float] = []
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda sec, **_kw: sleeps.append(sec))

    health = opend_watchdog.run_watchdog_check(
        required_capability=capability,
        retry_enabled=True,
        retry_interval_sec=3.0,
        retry_timeout_sec=25.0,
    )

    assert health.ok is True
    assert health.error_code is None
    assert health.error is None
    assert health.retrycount == 1
    assert health.action_taken == "readiness_retry_recovered"
    assert health.firstfailts is not None
    assert health.recoveredts is not None
    assert sleeps == [1.0]
    assert not pending
    assert [ctx.closed for ctx in contexts] == [1, 1]


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("OpenD trade not logged in"),
        RuntimeError("OpenD not READY: {'program_status_type': 'INITING'}"),
        ConnectionResetError("connection reset by peer"),
    ],
)
def test_watchdog_broker_transient_failure_recovers_on_second_attempt_without_leak(
    monkeypatch, exc: Exception
) -> None:
    gateways, pending = _patch_broker_gateways(monkeypatch, [exc, "ready"])
    sleeps: list[float] = []
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda sec, **_kw: sleeps.append(sec))

    health = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["222222"],
        trd_env="REAL",
        retry_enabled=True,
        retry_interval_sec=3.0,
        retry_timeout_sec=25.0,
    )

    assert health.ok is True
    assert health.error_code is None
    assert health.retrycount == 1
    assert health.action_taken == "readiness_retry_recovered"
    assert sleeps == [1.0]
    assert not pending
    assert [gw.closed for gw in gateways] == [1]


def test_watchdog_broker_exhausts_at_two_retries_with_bounded_delays(monkeypatch) -> None:
    gateways, pending = _patch_broker_gateways(
        monkeypatch,
        [
            RuntimeError("OpenD trade not logged in"),
            RuntimeError("OpenD trade not logged in"),
            RuntimeError("OpenD trade not logged in"),
        ],
    )
    sleeps: list[float] = []
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda sec, **_kw: sleeps.append(sec))

    health = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["222222"],
        trd_env="REAL",
        retry_enabled=True,
        retry_interval_sec=3.0,
        retry_timeout_sec=25.0,
    )

    assert health.ok is False
    assert health.error_code == "OPEND_TRD_NOT_LOGINED"
    assert health.retrycount == 2
    assert health.action_taken == "readiness_retry_exhausted"
    assert sleeps == [1.0, 2.0]
    assert not pending
    assert gateways == []


@pytest.mark.parametrize(
    "exc,expected_code,expected_action",
    [
        (RuntimeError("OpenD waiting phone verification code"), "OPEND_NEEDS_PHONE_VERIFY", "fail_fast_phone_verify"),
        (RuntimeError("需要图形验证码"), "OPEND_NEEDS_PIC_VERIFY", "fail_fast_pic_verify"),
        (RuntimeError("登录密码被修改,已退出登录"), "OPEND_LOGIN_INVALID", "fail_fast_login_invalid"),
        (RuntimeError("请求频率太高，请稍后再试"), "OPEND_RATE_LIMIT", "no_retry_rate_limit"),
        (RuntimeError("ensure_broker_ready failed: expected_account_ids is empty"), "OPEND_API_ERROR", "fail_fast_config_error"),
        (RuntimeError("ensure_broker_ready failed: trd_env is empty"), "OPEND_API_ERROR", "fail_fast_config_error"),
        (
            RuntimeError("OpenD required broker identities are unavailable for trd_env=REAL: missing=['**2222']"),
            "OPEND_API_ERROR",
            "fail_fast_config_error",
        ),
        (PluginUnavailableError("install broker-futu"), "OPEND_API_ERROR", "fail_fast_config_error"),
    ],
)
def test_watchdog_broker_hard_auth_rate_limit_and_bad_config_zero_retry(
    monkeypatch, exc: Exception, expected_code: str, expected_action: str | None
) -> None:
    calls = 0

    def _build(**_kwargs):
        nonlocal calls
        calls += 1
        raise exc

    monkeypatch.setattr(futu_gateway, "build_ready_futu_broker_gateway", _build)
    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda *_a, **_k: pytest.fail("must not sleep/retry"))

    health = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["222222"],
        trd_env="REAL",
        retry_enabled=True,
        retry_interval_sec=1.0,
        retry_timeout_sec=25.0,
    )

    assert calls == 1
    assert health.ok is False
    assert health.error_code == expected_code
    assert health.action_taken == expected_action
    assert health.retrycount is None


@pytest.mark.parametrize(
    "message,expected_code,expected_action",
    [
        ("需要手机验证码", "OPEND_NEEDS_PHONE_VERIFY", "fail_fast_phone_verify"),
        ("需要图形验证码", "OPEND_NEEDS_PIC_VERIFY", "fail_fast_pic_verify"),
        ("登录密码被修改,已退出登录", "OPEND_LOGIN_INVALID", "fail_fast_login_invalid"),
        ("rate limit exceeded", "OPEND_RATE_LIMIT", "no_retry_rate_limit"),
    ],
)
def test_watchdog_quote_and_both_hard_auth_and_rate_limit_zero_retry_even_when_retry_enabled(
    monkeypatch, message: str, expected_code: str, expected_action: str
) -> None:
    contexts, pending = _patch_quote_contexts(monkeypatch, [(-1, message)])
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda *_a, **_k: pytest.fail("must not sleep/retry"))

    health = opend_watchdog.run_watchdog_check(
        required_capability="both",
        retry_enabled=True,
        retry_interval_sec=1.0,
        retry_timeout_sec=25.0,
    )

    assert health.ok is False
    assert health.error_code == expected_code
    assert health.action_taken == expected_action
    assert health.retrycount is None
    assert not pending
    assert [ctx.closed for ctx in contexts] == [1]


@pytest.mark.parametrize("capability", ["broker", "quote", "both"])
def test_watchdog_retry_enabled_false_keeps_single_probe(monkeypatch, capability: str) -> None:
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda *_a, **_k: pytest.fail("must not retry"))
    if capability == "broker":
        calls = 0

        def _build(**_kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("OpenD trade not logged in")

        monkeypatch.setattr(futu_gateway, "build_ready_futu_broker_gateway", _build)
        monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)
        health = opend_watchdog.run_watchdog_check(
            required_capability="broker",
            expected_account_ids=["222222"],
            retry_enabled=False,
        )
        assert calls == 1
        assert health.error_code == "OPEND_TRD_NOT_LOGINED"
    else:
        state = (
            {"program_status_type": "READY", "qot_logined": False, "trd_logined": True}
            if capability == "quote"
            else {"program_status_type": "READY", "qot_logined": True, "trd_logined": False}
        )
        contexts, pending = _patch_quote_contexts(monkeypatch, [(0, state)])
        health = opend_watchdog.run_watchdog_check(required_capability=capability, retry_enabled=False)
        assert not pending
        assert [ctx.closed for ctx in contexts] == [1]
        assert health.error_code == ("OPEND_QOT_NOT_LOGINED" if capability == "quote" else "OPEND_TRD_NOT_LOGINED")
    assert health.ok is False
    assert health.retrycount is None
    assert health.action_taken is None


def test_watchdog_readiness_retry_respects_timeout_and_deadline_cancellation(monkeypatch) -> None:
    # Case 1: retry_timeout_sec == 0 stops after initial probe without sleep.
    calls = 0

    def _build(**_kwargs):
        nonlocal calls
        calls += 1
        raise RuntimeError("OpenD trade not logged in")

    monkeypatch.setattr(futu_gateway, "build_ready_futu_broker_gateway", _build)
    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda *_a, **_k: pytest.fail("no budget to sleep"))
    health = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["222222"],
        retry_enabled=True,
        retry_timeout_sec=0.0,
    )
    assert calls == 1 and health.ok is False and health.retrycount is None

    # Case 2: deadline reached during backoff raises TimeoutError immediately.
    clock = [100.0]
    monkeypatch.setattr(opend_watchdog.time, "monotonic", lambda: clock[0])
    from src.infrastructure import fetch_control

    monkeypatch.setattr(fetch_control.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        fetch_control.time,
        "sleep",
        lambda duration: clock.__setitem__(0, clock[0] + duration),
    )
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", fetch_control.wait_fetch_control)
    calls = 0
    with pytest.raises(TimeoutError, match="deadline"):
        opend_watchdog.run_watchdog_check(
            required_capability="broker",
            expected_account_ids=["222222"],
            retry_enabled=True,
            retry_interval_sec=3.0,
            retry_timeout_sec=25.0,
            deadline=100.3,
        )
    assert calls == 1
    assert clock[0] == pytest.approx(100.3)


def test_watchdog_transient_then_hard_auth_stops_immediately(monkeypatch) -> None:
    gateways, pending = _patch_broker_gateways(
        monkeypatch,
        [
            RuntimeError("OpenD trade not logged in"),
            RuntimeError("需要手机验证码"),
            RuntimeError("should never reach attempt 3"),
        ],
    )
    sleeps: list[float] = []
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda sec, **_kw: sleeps.append(sec))

    health = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["222222"],
        retry_enabled=True,
        retry_interval_sec=3.0,
        retry_timeout_sec=25.0,
    )

    assert health.ok is False
    assert health.error_code == "OPEND_NEEDS_PHONE_VERIFY"
    assert health.action_taken == "fail_fast_phone_verify"
    assert health.retrycount == 1
    assert sleeps == [1.0]
    assert len(pending) == 1
    assert gateways == []


def test_opend_guard_account_scopes_do_not_clobber_each_other(monkeypatch, tmp_path: Path) -> None:
    sends: list[dict] = []
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            send_fn=lambda **kwargs: sends.append(kwargs) or {"delivery_confirmed": True},
            normalize_fn=lambda **_: {},
            failure_stage="send_wechat_clawbot_message",
        ),
    )
    cfg = _dual_account_cfg(alert_threshold=2)

    # sy fails once (count=1 < threshold=2), lx recovers and project quote recovers.
    assert opend_guard.send_opend_alert(
        tmp_path, cfg, error_code="OPEND_TRD_NOT_LOGINED", message_text="sy trade down",
        scope="account:sy", account="sy",
    ) is False
    assert opend_guard.send_opend_recovery_notice(tmp_path, cfg, scope="account:lx", account="lx") is False
    assert opend_guard.send_opend_recovery_notice(tmp_path, cfg, scope="project", account="all") is False

    # sy fails a second time -> count reaches 2 -> alert fires for account=sy ONLY.
    assert opend_guard.send_opend_alert(
        tmp_path, cfg, error_code="OPEND_TRD_NOT_LOGINED", message_text="sy trade down",
        scope="account:sy", account="sy",
    ) is True
    assert len(sends) == 1
    alerts_state = json.loads((tmp_path / "output_shared/state/system_alerts.json").read_text())
    entries = list(alerts_state.values())
    assert len(entries) == 1
    assert entries[0]["account"] == "sy"
    assert entries[0]["status"] == "failed"

    # Healthy lx recovery must NOT resolve sy's active incident or reset sy's counter.
    assert opend_guard.send_opend_recovery_notice(tmp_path, cfg, scope="account:lx", account="lx") is False
    alerts_state = json.loads((tmp_path / "output_shared/state/system_alerts.json").read_text())
    assert list(alerts_state.values())[0]["status"] == "failed"

    # sy recovery resolves sy's incident.
    assert opend_guard.send_opend_recovery_notice(tmp_path, cfg, scope="account:sy", account="sy") is True
    alerts_state = json.loads((tmp_path / "output_shared/state/system_alerts.json").read_text())
    assert list(alerts_state.values())[0]["status"] == "recovered"


def test_shared_quote_failure_and_all_broker_failure_remain_fail_closed(
    fake_runlog_factory, tmp_path: Path
) -> None:
    cfg = _dual_account_cfg(include_quote=True)

    # Scenario A: shared quote probe fails -> broker probes are NOT invoked, both accounts written unhealthy.
    probed: list[tuple[int, str]] = []
    last_runs: list[tuple[str, dict]] = []
    events: list[dict] = []

    class _State:
        @staticmethod
        def write_account_last_run(_base, acct, payload):
            last_runs.append((acct, payload))

    def _quote_fails(**kwargs):
        probed.append((kwargs["port"], kwargs["required_capability"]))
        return {"ok": False, "error_code": "OPEND_QOT_NOT_LOGINED", "message": "OpenD 行情未登录"}

    outcome_quote = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=True,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events),
        safe_data_fn=lambda d: d,
        utc_now_fn=lambda: "2026-12-29T08:50:11Z",
        audit_fn=lambda *a, **k: None,
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=_quote_fails,
        parse_last_json_obj=lambda _t: {},
        classify_failure=lambda **_k: {},
        resolve_watchlist_config=lambda c: c["symbols"],
        is_futu_fetch_source=lambda s: s == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=build_opend_unhealthy_execution_plan,
        mark_opend_phone_verify_pending=lambda *a, **k: None,
        send_opend_alert=lambda *a, **k: False,
        send_opend_recovery_notice=lambda *a, **k: False,
        state_repo=_State,
    )
    assert outcome_quote.should_continue is False
    assert outcome_quote.return_code == 2
    assert probed == [(11111, "quote")]
    assert sorted(acct for acct, _ in last_runs) == ["lx", "sy"]
    assert all(payload["error_code"] == "OPEND_QOT_NOT_LOGINED" for _, payload in last_runs)

    # Scenario B: quote passes, BOTH lx and sy broker probes fail -> full fail-closed.
    probed.clear()
    last_runs.clear()
    events.clear()

    def _all_brokers_fail(**kwargs):
        probed.append((kwargs["port"], kwargs["required_capability"]))
        if kwargs["required_capability"] == "quote":
            return {"ok": True}
        return {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "OpenD 交易未登录"}

    outcome_brokers = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=True,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events),
        safe_data_fn=lambda d: d,
        utc_now_fn=lambda: "2026-12-29T08:50:11Z",
        audit_fn=lambda *a, **k: None,
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=_all_brokers_fail,
        parse_last_json_obj=lambda _t: {},
        classify_failure=lambda **_k: {},
        resolve_watchlist_config=lambda c: c["symbols"],
        is_futu_fetch_source=lambda s: s == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=build_opend_unhealthy_execution_plan,
        mark_opend_phone_verify_pending=lambda *a, **k: None,
        send_opend_alert=lambda *a, **k: False,
        send_opend_recovery_notice=lambda *a, **k: False,
        state_repo=_State,
    )
    assert outcome_brokers.should_continue is False
    assert outcome_brokers.return_code == 2
    assert probed == [(11111, "quote"), (11111, "broker"), (11112, "broker")]
    assert sorted(acct for acct, _ in last_runs) == ["lx", "sy"]


def test_identical_broker_probes_are_deduplicated(tmp_path: Path, fake_runlog_factory) -> None:
    cfg = _dual_account_cfg(include_quote=True)
    # Point both lx and sy to the exact same broker endpoint + account_id tuple.
    cfg["account_settings"]["sy"]["futu"] = dict(cfg["account_settings"]["lx"]["futu"])

    probes = required_opend_probes(
        cfg,
        ["lx", "sy"],
        resolve_watchlist_config=lambda c: c["symbols"],
        is_futu_fetch_source=lambda s: s == "futu",
    )
    assert len(probes) == 2  # 1 quote + 1 deduplicated broker

    calls: list[dict] = []
    outcome = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=True,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory([]),
        safe_data_fn=lambda d: d,
        utc_now_fn=lambda: "2026-12-29T08:50:11Z",
        audit_fn=lambda *a, **k: None,
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: calls.append(kw) or {"ok": True},
        parse_last_json_obj=lambda _t: {},
        classify_failure=lambda **_k: {},
        resolve_watchlist_config=lambda c: c["symbols"],
        is_futu_fetch_source=lambda s: s == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=build_opend_unhealthy_execution_plan,
        mark_opend_phone_verify_pending=lambda *a, **k: None,
        send_opend_alert=lambda *a, **k: False,
        send_opend_recovery_notice=lambda *a, **k: False,
        state_repo=state_repo,
    )
    assert outcome.should_continue is True
    assert len(calls) == 2


def test_guard_flow_partial_broker_isolation_recalculates_default_account_and_phone_pending(
    tmp_path: Path, fake_runlog_factory
) -> None:
    cfg = _dual_account_cfg(include_quote=True)
    events: list[dict] = []
    marked: list[str] = []
    cleared: list[bool] = []

    def _sy_phone_verify(**kwargs):
        if kwargs["required_capability"] == "broker" and kwargs["port"] == 11112:
            return {"ok": False, "error_code": "OPEND_NEEDS_PHONE_VERIFY", "message": "OpenD 需要手机验证码登录"}
        return {"ok": True}

    quiet = lambda *a, **k: None
    outcome = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["sy", "lx"],
            default_account="sy",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory(events),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _guard: accounts,
            is_opend_phone_verify_pending_fn=lambda _base: True,
            clear_opend_phone_verify_pending_fn=lambda _base: cleared.append(True),
            mark_opend_phone_verify_pending_fn=lambda _base, detail="": marked.append(detail),
            run_opend_watchdog_fn=_sy_phone_verify,
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )

    assert outcome.should_continue is True
    assert outcome.return_code == 2
    assert outcome.accounts == ["lx"]
    assert outcome.default_account == "lx"
    assert set(outcome.blocked_accounts) == {"sy"}
    assert outcome.blocked_accounts["sy"]["error_code"] == "OPEND_NEEDS_PHONE_VERIFY"
    # Partial failure MUST keep phone-verify pending marker intact (never clear while sy is failing).
    assert len(marked) == 1
    assert cleared == []

    # Full recovery under --opend-phone-verify-continue clears the marker.
    outcome_ok = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["sy", "lx"],
            default_account="sy",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _guard: accounts,
            is_opend_phone_verify_pending_fn=lambda _base: True,
            clear_opend_phone_verify_pending_fn=lambda _base: cleared.append(True),
            mark_opend_phone_verify_pending_fn=lambda _base, detail="": marked.append(detail),
            run_opend_watchdog_fn=lambda **_kw: {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert outcome_ok.should_continue is True
    assert outcome_ok.return_code == 0
    assert outcome_ok.accounts == ["sy", "lx"]
    assert outcome_ok.blocked_accounts == {}
    assert cleared == [True]


def test_dual_account_partial_broker_isolation_end_to_end_tick_cron_and_incidents(
    monkeypatch, tmp_path: Path
) -> None:
    """lx(11111) healthy + sy(11112) OPEND_TRD_NOT_LOGINED: lx completes, sy isolated, rc=2, incidents only blame sy."""
    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()

    sends: list[dict] = []
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            send_fn=lambda **kwargs: sends.append(kwargs) or {"delivery_confirmed": True},
            normalize_fn=lambda **_: {},
            failure_stage="send_wechat_clawbot_message",
        ),
    )

    executed_accounts: list[list[str]] = []
    notified_accounts: list[tuple[str, ...]] = []

    def _fake_watchdog(**kwargs):
        if kwargs["required_capability"] == "broker" and kwargs["port"] == 11112:
            return {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "OpenD 交易未登录"}
        return {"ok": True, "message": "OpenD 健康"}

    def _fake_scheduler_context(request):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        assert request.accounts == ["lx"]
        decision = {
            "should_run_scan": True,
            "should_notify": True,
            "in_run_window": True,
            "reason": "due",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=runtime_root / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=5,
                scheduler_decision=decision,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=True, reason="due"),
                notify_decision_by_account={"lx": True},
                scan_decision_by_account={"lx": {"should_run": True, "scheduler_decision": decision}},
                should_run_global=True,
                reason_global="due",
            ),
        )

    def _fake_account_execution(request):
        executed_accounts.append(list(request.account_ids))
        assert request.account_ids == ["lx"]
        return TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={"lx": "2026-12-29T10:00:00-05:00"},
            scan_outcomes={"lx": True},
        )

    def _fake_prepare_briefs(**kwargs):
        assert kwargs["ran_pipeline_accounts"] == ["lx"]
        return TickBriefPreparation(
            markets=("US",),
            sources={
                ("lx", "US"): {
                    "pipeline_reliable": True,
                    "persisted": {"current_brief_digest": "digest-lx"},
                }
            },
            scan_outcomes_by_account={"lx": True},
        )

    def _fake_notify(request):
        notified_accounts.append(tuple(request.account_ids))
        assert request.account_ids == ("lx",)
        return TickNotificationOutcome(
            sent_accounts=("lx",),
            would_send_accounts=("lx",),
            notify_failures=(),
            notify_summary={"sent": 1, "failed": 0},
            channel="wechat_clawbot",
            target="test_target",
        )

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", _fake_watchdog)
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _fake_scheduler_context)
    monkeypatch.setattr(multi_account_tick, "mark_scheduler_accounts", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_tick_account_execution", _fake_account_execution)
    monkeypatch.setattr(multi_account_tick, "prepare_tick_briefs", _fake_prepare_briefs)
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(multi_account_tick, "run_tick_notification_flow", _fake_notify)
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)

    def _run_child_in_process(command, **kwargs):
        child_env = kwargs["env"]
        for key, value in child_env.items():
            monkeypatch.setenv(key, value)
        rc = multi_account_tick.main(
            ["--config", str(cfg_path), "--accounts", "lx", "sy", "--market-config", "us"]
        )
        return subprocess.CompletedProcess(command, rc)

    cron_rc = tick_cron.run_tick_cron(
        market="us",
        accounts=["lx", "sy"],
        config_path=str(cfg_path),
        lock_path=str(tmp_path / "tick.lock"),
        runtime_root=runtime_root,
        run_cmd=_run_child_in_process,
        preflight_config_fn=None,
        environ={},
    )

    assert cron_rc == 2
    assert executed_accounts == [["lx"]]
    assert notified_accounts == [("lx",)]

    # Only sy has opend_unhealthy in account last_run; lx was NOT poisoned.
    sy_last_run = json.loads((runtime_root / "output_accounts/sy/state/last_run.json").read_text())
    assert sy_last_run["reason"] == "opend_unhealthy"
    assert sy_last_run["error_code"] == "OPEND_TRD_NOT_LOGINED"
    assert not (runtime_root / "output_accounts/lx/state/last_run.json").exists()

    # Shared last_run preserves real outcomes for both accounts.
    shared_last_run = json.loads((runtime_root / "output_shared/state/last_run.json").read_text())
    assert shared_last_run["scan_outcomes"] == {"lx": True, "sy": False}
    assert shared_last_run["sent_accounts"] == ["lx"]

    # Wrapper latest result & child completion receipt attribute failure ONLY to sy.
    latest_cron = json.loads(
        (runtime_root / "output_shared/state/current/tick_cron_last_result.us.current.json").read_text()
    )
    assert latest_cron["status"] == "failed"
    assert latest_cron["rc"] == 2
    assert latest_cron["accounts"] == ["sy"]

    receipts = list((runtime_root / "output_runs").glob("*/state/child_tick_completion.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text())
    assert receipt["status"] == "failed"
    assert receipt["rc"] == 2
    assert receipt["accounts"] == ["lx", "sy"]
    by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
    assert by_acct["lx"]["scan_ok"] is True and by_acct["lx"]["notify_failed"] is False
    assert by_acct["sy"]["scan_ok"] is False

    # Read-only incidents report ONLY sy — zero incidents for healthy lx.
    result, _warnings, _meta = incidents.list_incidents(repo_root=tmp_path, runtime_root=runtime_root, config_key="us")
    incident_rows = result["incidents"]
    assert incident_rows
    assert all(row["account"] == "sy" for row in incident_rows)
    assert {"TICK_EXEC_FAILED", "OPEND_TRD_NOT_LOGINED"} <= {row["error_code"] for row in incident_rows}
    assert not any(row["account"] == "lx" for row in incident_rows)


def test_dual_account_partial_isolation_no_send_keeps_lx_last_run_clean_and_exits_2(
    monkeypatch, tmp_path: Path
) -> None:
    cfg = _dual_account_cfg(include_quote=True)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime_root))

    def _fake_watchdog(**kwargs):
        if kwargs["required_capability"] == "broker" and kwargs["port"] == 11112:
            return {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "OpenD 交易未登录"}
        return {"ok": True}

    def _fake_scheduler_context(request):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        decision = {"should_run_scan": True, "should_notify": False, "in_run_window": True, "reason": "due"}
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=runtime_root / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=3,
                scheduler_decision=decision,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=False, reason="due"),
                notify_decision_by_account={"lx": False},
                scan_decision_by_account={"lx": {"should_run": True, "scheduler_decision": decision}},
                should_run_global=True,
                reason_global="due",
            ),
        )

    def _fake_account_execution(request):
        assert request.account_ids == ["lx"]
        return TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={},
            scan_outcomes={"lx": True},
        )

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", _fake_watchdog)
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _fake_scheduler_context)
    monkeypatch.setattr(multi_account_tick, "run_tick_account_execution", _fake_account_execution)
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(markets=("US",), sources={}, scan_outcomes_by_account={"lx": True}),
    )
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: TickNotificationOutcome(skip_reason="no_daily_brief_delivery"),
    )
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)

    rc = multi_account_tick.main(
        ["--config", str(cfg_path), "--accounts", "lx", "sy", "--market-config", "us", "--no-send"]
    )
    assert rc == 2

    lx_last_run = json.loads((runtime_root / "output_accounts/lx/state/last_run.json").read_text())
    sy_last_run = json.loads((runtime_root / "output_accounts/sy/state/last_run.json").read_text())
    assert lx_last_run["scan_ok"] is True
    assert "error_code" not in lx_last_run
    assert sy_last_run["reason"] == "opend_unhealthy"
    assert sy_last_run["error_code"] == "OPEND_TRD_NOT_LOGINED"


def test_dual_account_partial_isolation_scheduler_skip_still_exits_2_and_attributes_only_sy(
    monkeypatch, tmp_path: Path
) -> None:
    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()

    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            send_fn=lambda **_kwargs: {"delivery_confirmed": True},
            normalize_fn=lambda **_: {},
            failure_stage="send_wechat_clawbot_message",
        ),
    )

    def _fake_watchdog(**kwargs):
        if kwargs["required_capability"] == "broker" and kwargs["port"] == 11112:
            return {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "OpenD 交易未登录"}
        return {"ok": True}

    def _fake_scheduler_skip(request):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        assert request.accounts == ["lx"]
        decision = {"should_run_scan": False, "should_notify": False, "in_run_window": False, "reason": "outside_window"}
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=runtime_root / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=decision,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=False, reason="outside_window"),
                notify_decision_by_account={"lx": False},
                scan_decision_by_account={"lx": {"should_run": False, "scheduler_decision": decision}},
                should_run_global=False,
                reason_global="outside_window",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", _fake_watchdog)
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _fake_scheduler_skip)

    def _run_child(command, **kwargs):
        for key, value in kwargs["env"].items():
            monkeypatch.setenv(key, value)
        rc = multi_account_tick.main(
            ["--config", str(cfg_path), "--accounts", "lx", "sy", "--market-config", "us"]
        )
        return subprocess.CompletedProcess(command, rc)

    cron_rc = tick_cron.run_tick_cron(
        market="us",
        accounts=["lx", "sy"],
        config_path=str(cfg_path),
        lock_path=str(tmp_path / "tick.lock"),
        runtime_root=runtime_root,
        run_cmd=_run_child,
        preflight_config_fn=None,
        environ={},
    )

    assert cron_rc == 2
    latest_cron = json.loads(
        (runtime_root / "output_shared/state/current/tick_cron_last_result.us.current.json").read_text()
    )
    assert latest_cron["status"] == "failed"
    assert latest_cron["accounts"] == ["sy"]
    result, _warnings, _meta = incidents.list_incidents(repo_root=tmp_path, runtime_root=runtime_root, config_key="us")
    assert result["incidents"]
    assert all(row["account"] == "sy" for row in result["incidents"])
    assert not any(row["account"] == "lx" for row in result["incidents"])


def test_p1_1_partial_broker_isolation_never_trips_project_guard_across_four_rounds(
    monkeypatch, tmp_path: Path
) -> None:
    """Four consecutive partial-isolation rounds keep real project_guard closed and lx running."""
    from datetime import datetime, timedelta, timezone

    from src.application.multi_tick import project_guard

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["project_guard"] = {
        "enabled": True,
        "min_run_interval_sec": 0,
        "circuit_failure_threshold": 3,
        "circuit_window_sec": 300,
        "circuit_open_sec": 300,
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime_root))

    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            send_fn=lambda **_kwargs: {"delivery_confirmed": True},
            normalize_fn=lambda **_: {},
            failure_stage="send_wechat_clawbot_message",
        ),
    )

    executed_rounds: list[list[str]] = []

    def _fake_watchdog(**kwargs):
        if kwargs["required_capability"] == "broker" and kwargs["port"] == 11112:
            return {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "OpenD 交易未登录"}
        return {"ok": True}

    def _fake_scheduler_context(request):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        assert request.accounts == ["lx"]
        decision = {
            "should_run_scan": True,
            "should_notify": True,
            "in_run_window": True,
            "reason": "due",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=runtime_root / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=3,
                scheduler_decision=decision,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=True, reason="due"),
                notify_decision_by_account={"lx": True},
                scan_decision_by_account={"lx": {"should_run": True, "scheduler_decision": decision}},
                should_run_global=True,
                reason_global="due",
            ),
        )

    def _fake_account_execution(request):
        executed_rounds.append(list(request.account_ids))
        return TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={"lx": "2026-12-29T10:00:00-05:00"},
            scan_outcomes={"lx": True},
        )

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", _fake_watchdog)
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _fake_scheduler_context)
    monkeypatch.setattr(multi_account_tick, "mark_scheduler_accounts", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_tick_account_execution", _fake_account_execution)
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(
            markets=("US",),
            sources={("lx", "US"): {"pipeline_reliable": True, "persisted": {"current_brief_digest": "d"}}},
            scan_outcomes_by_account={"lx": True},
        ),
    )
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: TickNotificationOutcome(
            sent_accounts=("lx",),
            would_send_accounts=("lx",),
            notify_failures=(),
            notify_summary={"sent": 1, "failed": 0},
            channel="wechat_clawbot",
            target="test_target",
        ),
    )
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)

    from src.application import tick_run_context

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    base_dt = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
    for idx in range(4):
        tick_dt = base_dt + timedelta(minutes=idx)
        monkeypatch.setattr(
            multi_account_tick,
            "build_tick_idempotency_context",
            lambda *a, _dt=tick_dt, **kw: orig_build_ctx(*a, now_utc=_dt, **kw),
        )
        rc = multi_account_tick.main(
            ["--config", str(cfg_path), "--accounts", "lx", "sy", "--market-config", "us"]
        )
        assert rc == 2

    assert executed_rounds == [["lx"], ["lx"], ["lx"], ["lx"]]
    guard_state = json.loads(project_guard.project_guard_state_path(runtime_root).read_text())
    assert guard_state["state"] == "closed"
    assert guard_state["failures"] == []


@pytest.mark.parametrize("same_port", [False, True])
def test_p1_2_phone_verify_scoped_by_port_and_same_port_distinct_identity(
    monkeypatch, tmp_path: Path, same_port: bool
) -> None:
    """sy phone verify pauses ONLY sy on next tick without blocking healthy lx or blaming lx."""
    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    if same_port:
        cfg["account_settings"]["sy"]["futu"]["port"] = 11111
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()

    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            send_fn=lambda **_kwargs: {"delivery_confirmed": True},
            normalize_fn=lambda **_: {},
            failure_stage="send_wechat_clawbot_message",
        ),
    )

    probes_seen: list[tuple[str, int, tuple[str, ...]]] = []

    def _round1_watchdog(**kwargs):
        cap = kwargs["required_capability"]
        ids = tuple(kwargs.get("expected_account_ids") or ())
        probes_seen.append((cap, kwargs["port"], ids))
        if cap == "broker" and ids == ("222222",):
            return {"ok": False, "error_code": "OPEND_NEEDS_PHONE_VERIFY", "message": "OpenD 需要手机验证码登录"}
        return {"ok": True}

    def _fake_scheduler_context(request):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        assert request.accounts == ["lx"]
        decision = {
            "should_run_scan": True,
            "should_notify": True,
            "in_run_window": True,
            "reason": "due",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=runtime_root / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=3,
                scheduler_decision=decision,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=True, reason="due"),
                notify_decision_by_account={"lx": True},
                scan_decision_by_account={"lx": {"should_run": True, "scheduler_decision": decision}},
                should_run_global=True,
                reason_global="due",
            ),
        )

    executed: list[list[str]] = []

    def _fake_account_execution(request):
        executed.append(list(request.account_ids))
        return TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={"lx": "2026-12-29T10:00:00-05:00"},
            scan_outcomes={"lx": True},
        )

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", _round1_watchdog)
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _fake_scheduler_context)
    monkeypatch.setattr(multi_account_tick, "mark_scheduler_accounts", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_tick_account_execution", _fake_account_execution)
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(
            markets=("US",),
            sources={("lx", "US"): {"pipeline_reliable": True, "persisted": {"current_brief_digest": "d"}}},
            scan_outcomes_by_account={"lx": True},
        ),
    )
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: TickNotificationOutcome(
            sent_accounts=("lx",),
            would_send_accounts=("lx",),
            notify_failures=(),
            notify_summary={"sent": 1, "failed": 0},
            channel="wechat_clawbot",
            target="test_target",
        ),
    )
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)

    from datetime import datetime, timedelta, timezone
    from src.application import tick_run_context

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)

    def _run_round(minute_offset: int) -> int:
        monkeypatch.setattr(
            multi_account_tick,
            "build_tick_idempotency_context",
            lambda *a, _dt=t0 + timedelta(minutes=minute_offset), **kw: orig_build_ctx(*a, now_utc=_dt, **kw),
        )

        def _child(command, **kwargs):
            for k, v in kwargs["env"].items():
                monkeypatch.setenv(k, v)
            rc = multi_account_tick.main(
                ["--config", str(cfg_path), "--accounts", "lx", "sy", "--market-config", "us"]
            )
            return subprocess.CompletedProcess(command, rc)

        return tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick.lock"),
            runtime_root=runtime_root,
            run_cmd=_child,
            preflight_config_fn=None,
            environ={},
        )

    assert _run_round(0) == 2
    pending_state = opend_guard.read_opend_phone_verify_pending_state(runtime_root)
    assert pending_state["pending"] is True
    assert pending_state["global_pending"] is False
    expected_sy_scope = opend_guard.opend_probe_scope_id(
        capability="broker",
        host="127.0.0.1",
        port=11111 if same_port else 11112,
        account_ids=("222222",),
        trd_env="REAL",
    )
    assert set(pending_state["entries"]) == {expected_sy_scope}

    # Round 2 without --opend-phone-verify-continue: sy must NOT be probed; lx MUST still run!
    probes_seen.clear()
    assert _run_round(1) == 2
    assert ("broker", 11111 if same_port else 11112, ("222222",)) not in probes_seen
    assert ("broker", 11111, ("111111",)) in probes_seen
    assert executed == [["lx"], ["lx"]]

    inc_data, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=runtime_root, config_key="us")
    assert not any(row["account"] == "lx" for row in inc_data["incidents"])
    assert any(row["account"] == "sy" and row["error_code"] == "TICK_EXEC_FAILED" for row in inc_data["incidents"])


def test_p1_2_phone_verify_continue_subset_and_cas_preserve_unprobed_or_newer_marker(
    tmp_path: Path, fake_runlog_factory
) -> None:
    cfg = _dual_account_cfg(include_quote=True)
    sy_scope = opend_guard.opend_probe_scope_id(
        capability="broker", host="127.0.0.1", port=11112, account_ids=("222222",), trd_env="REAL",
    )
    opend_guard.mark_opend_phone_verify_pending(
        tmp_path,
        detail="sy needs phone verify",
        scope_id=sy_scope,
        capability="broker",
        host="127.0.0.1",
        port=11112,
        trd_env="REAL",
        account_ids=("222222",),
        accounts=["sy"],
    )
    quiet = lambda *a, **k: None

    # Subset --accounts lx --opend-phone-verify-continue must NOT delete sy's pending entry!
    out_subset = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _g: accounts,
            run_opend_watchdog_fn=lambda **_kw: {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_subset.should_continue is True
    assert sy_scope in opend_guard.read_opend_phone_verify_pending_state(tmp_path)["entries"]

    # Concurrent rewrite during --accounts lx sy --opend-phone-verify-continue must NOT be deleted by stale CAS!
    def _concurrent_rewrite_watchdog(**kwargs):
        if kwargs["required_capability"] == "broker" and kwargs["port"] == 11112:
            # Simulate another process writing a brand-new phone verify marker with a new token.
            opend_guard.mark_opend_phone_verify_pending(
                tmp_path,
                detail="concurrent fresh phone verify",
                scope_id=sy_scope,
                capability="broker",
                host="127.0.0.1",
                port=11112,
                trd_env="REAL",
                account_ids=("222222",),
                accounts=["sy"],
            )
        return {"ok": True}

    out_concurrent = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx", "sy"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _g: accounts,
            run_opend_watchdog_fn=_concurrent_rewrite_watchdog,
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_concurrent.should_continue is True
    after_concurrent = opend_guard.read_opend_phone_verify_pending_state(tmp_path)
    assert after_concurrent["pending"] is True
    assert after_concurrent["entries"][sy_scope]["detail"] == "concurrent fresh phone verify"

    # Clean --accounts lx sy --opend-phone-verify-continue with matching token DOES clear the marker!
    out_clean = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx", "sy"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _g: accounts,
            run_opend_watchdog_fn=lambda **_kw: {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_clean.should_continue is True
    assert opend_guard.is_opend_phone_verify_pending(tmp_path) is False


@pytest.mark.parametrize("mode", ["no_send", "force", "omitted_accounts"])
def test_p1_3_tick_cron_preserves_failed_account_attribution_for_no_send_force_and_omitted_accounts(
    monkeypatch, tmp_path: Path, mode: str
) -> None:
    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()

    sends: list[dict] = []
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            send_fn=lambda **kwargs: sends.append(kwargs) or {"delivery_confirmed": True},
            normalize_fn=lambda **_: {},
            failure_stage="send_wechat_clawbot_message",
        ),
    )

    def _fake_watchdog(**kwargs):
        if kwargs["required_capability"] == "broker" and kwargs["port"] == 11112:
            return {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "OpenD 交易未登录"}
        return {"ok": True}

    def _fake_scheduler_context(request):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        assert request.accounts == ["lx"]
        decision = {
            "should_run_scan": True,
            "should_notify": mode != "no_send",
            "in_run_window": True,
            "reason": "due",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=runtime_root / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=3,
                scheduler_decision=decision,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=mode != "no_send", reason="due"),
                notify_decision_by_account={"lx": mode != "no_send"},
                scan_decision_by_account={"lx": {"should_run": True, "scheduler_decision": decision}},
                should_run_global=True,
                reason_global="due",
            ),
        )

    def _fake_account_execution(request):
        assert request.account_ids == ["lx"]
        return TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={"lx": "2026-12-29T10:00:00-05:00"},
            scan_outcomes={"lx": True},
        )

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", _fake_watchdog)
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _fake_scheduler_context)
    monkeypatch.setattr(multi_account_tick, "mark_scheduler_accounts", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_tick_account_execution", _fake_account_execution)
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(
            markets=("US",),
            sources={("lx", "US"): {"pipeline_reliable": True, "persisted": {"current_brief_digest": "d"}}},
            scan_outcomes_by_account={"lx": True},
        ),
    )
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: (
            TickNotificationOutcome(skip_reason="no_daily_brief_delivery")
            if mode == "no_send"
            else TickNotificationOutcome(
                sent_accounts=("lx",),
                would_send_accounts=("lx",),
                notify_failures=(),
                notify_summary={"sent": 1, "failed": 0},
                channel="wechat_clawbot",
                target="test_target",
            )
        ),
    )
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)

    def _run_child(command, **kwargs):
        for k, v in kwargs["env"].items():
            monkeypatch.setenv(k, v)
        argv = ["--config", str(cfg_path), "--market-config", "us"]
        if mode != "omitted_accounts":
            argv.extend(["--accounts", "lx", "sy"])
        if mode == "no_send":
            argv.append("--no-send")
        if mode == "force":
            argv.append("--force")
        rc = multi_account_tick.main(argv)
        return subprocess.CompletedProcess(command, rc)

    cron_rc = tick_cron.run_tick_cron(
        market="us",
        accounts=None if mode == "omitted_accounts" else ["lx", "sy"],
        config_path=str(cfg_path),
        lock_path=str(tmp_path / "tick.lock"),
        runtime_root=runtime_root,
        no_send=(mode == "no_send"),
        force=(mode == "force"),
        run_cmd=_run_child,
        preflight_config_fn=None,
        environ={},
    )
    assert cron_rc == 2
    if mode == "no_send":
        assert sends == []

    latest = json.loads(
        (runtime_root / "output_shared/state/current/tick_cron_last_result.us.current.json").read_text()
    )
    assert latest["status"] == "failed"
    assert latest["accounts"] == ["sy"]

    inc_data, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=runtime_root, config_key="us")
    assert inc_data["incidents"]
    assert all(row["account"] == "sy" for row in inc_data["incidents"])
    assert not any(row["account"] in (None, "lx") for row in inc_data["incidents"])


@pytest.mark.parametrize("skip_mode", ["market_closed", "scheduler_skip", "delivery_only"])
def test_p1_4_unscanned_healthy_account_is_skipped_and_same_bucket_replay_keeps_attribution(
    monkeypatch, tmp_path: Path, skip_mode: str
) -> None:
    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()

    sends: list[dict] = []
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            send_fn=lambda **kwargs: sends.append(kwargs) or {"delivery_confirmed": True},
            normalize_fn=lambda **_: {},
            failure_stage="send_wechat_clawbot_message",
        ),
    )

    def _fake_watchdog(**kwargs):
        if kwargs["required_capability"] == "broker" and kwargs["port"] == 11112:
            return {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "OpenD 交易未登录"}
        return {"ok": True}

    def _fake_scheduler_context(request):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        assert request.accounts == ["lx"]
        should_run = skip_mode == "market_closed"
        in_window = skip_mode in {"market_closed", "delivery_only"}
        decision = {
            "should_run_scan": should_run,
            "should_notify": False,
            "in_run_window": in_window,
            "reason": skip_mode,
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=runtime_root / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=decision,
                scheduler_view=SimpleNamespace(should_run=should_run, should_notify=False, reason=skip_mode),
                notify_decision_by_account={"lx": False},
                scan_decision_by_account={"lx": {"should_run": should_run, "scheduler_decision": decision}},
                should_run_global=should_run,
                reason_global=skip_mode,
            ),
        )

    def _fake_account_execution(request):
        assert request.account_ids == ["lx"]
        return TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "market_closed_skipped", "")],
            account_metrics=[{"account": "lx", "ran_scan": False, "ran_pipeline": False, "scan_outcome": "market_closed_skipped"}],
            ran_any_pipeline=False,
            ran_pipeline_accounts=[],
            scheduled_scan_targets_by_account={},
            scan_outcomes={"lx": None},
        )

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", _fake_watchdog)
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _fake_scheduler_context)
    monkeypatch.setattr(multi_account_tick, "run_tick_account_execution", _fake_account_execution)
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(markets=("US",), sources={}, scan_outcomes_by_account={}),
    )
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: TickNotificationOutcome(skip_reason="no_daily_brief_delivery"),
    )
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)

    from datetime import datetime, timezone
    from src.application import tick_run_context

    fixed_now = datetime(2026, 12, 29, 10, 5, tzinfo=timezone.utc)
    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=fixed_now, **kw),
    )

    def _run_cron_once() -> int:
        def _child(command, **kwargs):
            for k, v in kwargs["env"].items():
                monkeypatch.setenv(k, v)
            rc = multi_account_tick.main(
                ["--config", str(cfg_path), "--accounts", "lx", "sy", "--market-config", "us"]
            )
            return subprocess.CompletedProcess(command, rc)

        return tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick.lock"),
            runtime_root=runtime_root,
            run_cmd=_child,
            preflight_config_fn=None,
            environ={},
        )

    # First run and same-bucket replay must produce identical attribution and zero lx blame.
    assert _run_cron_once() == 2
    sends_after_first = len(sends)
    assert _run_cron_once() == 2
    assert len(sends) == sends_after_first

    receipts = sorted((runtime_root / "output_runs").glob("*/state/child_tick_completion.json"))
    assert len(receipts) == 2
    for path in receipts:
        rec = json.loads(path.read_text())
        assert rec["status"] == "failed" and rec["rc"] == 2
        by_acct = {row["account"]: row for row in rec["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is None
        assert by_acct["lx"]["scan_status"] == "skipped"
        assert by_acct["sy"]["scan_ok"] is False

    latest = json.loads(
        (runtime_root / "output_shared/state/current/tick_cron_last_result.us.current.json").read_text()
    )
    assert latest["accounts"] == ["sy"]
    inc_data, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=runtime_root, config_key="us")
    assert all(row["account"] == "sy" for row in inc_data["incidents"])
    assert not any(row["account"] == "lx" for row in inc_data["incidents"])


def test_p1_5_watchdog_retry_budget_no_overrun_no_nested_retry_and_last_error_classification(
    monkeypatch,
) -> None:
    from src.infrastructure import fetch_control

    # Sub-case A: broker budget 0.25s with interval 3.0s must NOT sleep into 0-budget or run attempt 2.
    clock = [100.0]
    monkeypatch.setattr(opend_watchdog.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(fetch_control.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        fetch_control.time,
        "sleep",
        lambda duration: clock.__setitem__(0, clock[0] + duration),
    )
    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)
    broker_calls: list[dict] = []

    def _broker_fail(**kwargs):
        broker_calls.append(kwargs)
        raise RuntimeError("OpenD trade not logged in")

    monkeypatch.setattr(futu_gateway, "build_ready_futu_broker_gateway", _broker_fail)
    h_small = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["222222"],
        retry_enabled=True,
        retry_interval_sec=3.0,
        retry_timeout_sec=0.25,
    )
    assert len(broker_calls) == 1
    assert clock[0] == pytest.approx(100.0)
    assert h_small.ok is False and h_small.retrycount is None

    # Sub-case B: broker budget 0.25s with interval 0.1s passes attempt_deadline=100.25 and respects budget.
    broker_calls.clear()
    clock[0] = 100.0

    def _broker_slow_on_retry(**kwargs):
        broker_calls.append(kwargs)
        if len(broker_calls) == 1:
            raise RuntimeError("OpenD trade not logged in")
        assert kwargs["deadline"] == pytest.approx(100.25)
        clock[0] = 100.25
        fetch_control.check_fetch_control(kwargs["deadline"])
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(futu_gateway, "build_ready_futu_broker_gateway", _broker_slow_on_retry)
    h_bounded = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["222222"],
        retry_enabled=True,
        retry_interval_sec=0.1,
        retry_timeout_sec=0.25,
    )
    assert len(broker_calls) == 2
    assert h_bounded.ok is False
    assert h_bounded.action_taken == "readiness_retry_exhausted"
    assert h_bounded.retryelapsedms is not None and h_bounded.retryelapsedms <= 250

    # Sub-case C: quote/both with disconnect + STARTING must NOT nest retry_once (max 3 total calls, not 6).
    clock[0] = 100.0
    starting = {"program_status_type": "STARTING", "qot_logined": True, "trd_logined": True}
    contexts, pending = _patch_quote_contexts(
        monkeypatch,
        [ConnectionError("connection reset"), (0, starting), ConnectionError("connection reset")],
    )
    h_nested = opend_watchdog.run_watchdog_check(
        required_capability="both",
        retry_enabled=True,
        retry_interval_sec=1.0,
        retry_timeout_sec=25.0,
    )
    assert not pending
    assert len(contexts) == 3 and [c.closed for c in contexts] == [1, 1, 1]
    assert h_nested.retrycount == 2
    assert h_nested.action_taken == "readiness_retry_exhausted"

    # Sub-case D: connection refused -> rate limit classifies by LAST error (OPEND_RATE_LIMIT) and stops.
    clock[0] = 100.0
    contexts2, pending2 = _patch_quote_contexts(
        monkeypatch,
        [
            ConnectionError("connection refused"),
            RuntimeError("请求频率太高，请稍后再试"),
            (0, {"program_status_type": "READY", "qot_logined": True, "trd_logined": True}),
        ],
    )
    h_last = opend_watchdog.run_watchdog_check(
        required_capability="both",
        retry_enabled=True,
        retry_interval_sec=1.0,
        retry_timeout_sec=25.0,
    )
    assert h_last.ok is False
    assert h_last.error_code == "OPEND_RATE_LIMIT"
    assert h_last.action_taken == "no_retry_rate_limit"
    assert h_last.retrycount == 1
    assert len(contexts2) == 2 and len(pending2) == 1


@pytest.mark.parametrize("kind", ["cancelled", "deadline"])
def test_p1_6_fetch_control_cancel_and_deadline_propagate_without_account_fault_or_alert(
    tmp_path: Path, fake_runlog_factory, kind: str
) -> None:
    import time
    from functools import partial

    from src.infrastructure import external_services
    from src.infrastructure.fetch_control import _FetchControlTimeout

    cfg = _dual_account_cfg(include_quote=True)
    alerts: list[dict] = []
    last_runs: list[tuple[str, dict]] = []

    class _State:
        @staticmethod
        def write_account_last_run(_base, acct, payload):
            last_runs.append((acct, payload))

    if kind == "cancelled":
        runner = partial(external_services.run_opend_watchdog, cancelled=lambda: True)
    else:
        runner = partial(external_services.run_opend_watchdog, deadline=time.monotonic() - 1.0)

    with pytest.raises(_FetchControlTimeout):
        run_multi_tick_watchdog(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx", "sy"],
            no_send=False,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            safe_data_fn=lambda d: d,
            utc_now_fn=lambda: "2026-12-29T08:50:11Z",
            audit_fn=lambda *a, **k: None,
            on_guard_failure=lambda *a, **k: pytest.fail("must not mark project guard failure on cancel/deadline"),
            run_opend_watchdog=runner,
            parse_last_json_obj=lambda _t: {},
            classify_failure=lambda **_k: {},
            resolve_watchlist_config=lambda c: c["symbols"],
            is_futu_fetch_source=lambda s: s == "futu",
            resolve_multi_tick_engine_entrypoint=lambda **_k: {},
            build_opend_unhealthy_execution_plan=build_opend_unhealthy_execution_plan,
            mark_opend_phone_verify_pending=lambda *a, **k: pytest.fail("must not mark pending"),
            send_opend_alert=lambda *a, **k: alerts.append(k) or True,
            send_opend_recovery_notice=lambda *a, **k: False,
            state_repo=_State,
        )

    assert alerts == []
    assert last_runs == []


def test_p1_8_alert_lock_oserror_and_last_run_write_error_do_not_abort_healthy_account(
    monkeypatch, tmp_path: Path, fake_runlog_factory
) -> None:
    from contextlib import contextmanager

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)

    @contextmanager
    def _broken_lock(_base):
        raise OSError("alert lock unavailable")
        yield

    monkeypatch.setattr(opend_guard, "_alert_state_lock", _broken_lock)
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _p: pytest.fail("provider must not be called when alert lock fails"),
    )

    events: list[dict] = []
    audits: list[tuple] = []

    def _sy_fails(**kwargs):
        if kwargs["required_capability"] == "broker" and kwargs["port"] == 11112:
            return {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "OpenD 交易未登录"}
        return {"ok": True}

    outcome = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=False,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events),
        safe_data_fn=lambda d: d,
        utc_now_fn=lambda: "2026-12-29T08:50:11Z",
        audit_fn=lambda *a, **k: audits.append((a, k)),
        on_guard_failure=lambda *a, **k: pytest.fail("partial failure must not call on_guard_failure"),
        run_opend_watchdog=_sy_fails,
        parse_last_json_obj=lambda _t: {},
        classify_failure=lambda **_k: {},
        resolve_watchlist_config=lambda c: c["symbols"],
        is_futu_fetch_source=lambda s: s == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=build_opend_unhealthy_execution_plan,
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=opend_guard.send_opend_alert,
        send_opend_recovery_notice=opend_guard.send_opend_recovery_notice,
        state_repo=state_repo,
    )
    # Healthy lx MUST continue; sy MUST have last_run written cleanly!
    assert outcome.should_continue is True
    assert outcome.return_code == 2
    assert outcome.healthy_accounts == ("lx",)
    assert set(outcome.blocked_accounts) == {"sy"}
    sy_last_run = json.loads((tmp_path / "output_accounts/sy/state/last_run.json").read_text())
    assert sy_last_run["error_code"] == "OPEND_TRD_NOT_LOGINED"
    assert not (tmp_path / "output_accounts/lx/state/last_run.json").exists()

    # Sub-case B: write_account_last_run OSError is explicitly logged/audited (never silently swallowed).
    events2: list[dict] = []
    audits2: list[tuple] = []

    class _FailingStateRepo:
        @staticmethod
        def write_account_last_run(_base, _acct, _payload):
            raise OSError("disk full")

    outcome2 = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=True,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events2),
        safe_data_fn=lambda d: d,
        utc_now_fn=lambda: "2026-12-29T08:50:11Z",
        audit_fn=lambda *a, **k: audits2.append((a, k)),
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=_sy_fails,
        parse_last_json_obj=lambda _t: {},
        classify_failure=lambda **_k: {},
        resolve_watchlist_config=lambda c: c["symbols"],
        is_futu_fetch_source=lambda s: s == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=build_opend_unhealthy_execution_plan,
        mark_opend_phone_verify_pending=lambda *a, **k: None,
        send_opend_alert=lambda *a, **k: False,
        send_opend_recovery_notice=lambda *a, **k: False,
        state_repo=_FailingStateRepo,
    )
    assert outcome2.should_continue is True
    assert any(ev.get("error_code") == "ACCOUNT_LAST_RUN_WRITE_FAILED" for ev in events2)
    assert any(args[:2] == ("write", "write_account_last_run_failed") for args, _ in audits2)


def test_p2_1_config_validation_errors_never_misclassified_as_login_or_disconnect(
    monkeypatch,
) -> None:
    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda *_a, **_k: pytest.fail("must not retry"))

    for exc in (ValueError("invalid trd_env: PAPER"), RuntimeError("trd_env unsupported")):
        calls = 0

        def _build(**_kwargs):
            nonlocal calls
            calls += 1
            raise exc

        monkeypatch.setattr(futu_gateway, "build_ready_futu_broker_gateway", _build)
        h = opend_watchdog.run_watchdog_check(
            required_capability="broker",
            expected_account_ids=["222222"],
            retry_enabled=True,
        )
        assert calls == 1
        assert h.ok is False
        assert h.error_code == "OPEND_API_ERROR"
        assert h.retrycount is None

    # Quote ValueError('invalid socket config') must NOT be retried as a disconnect error.
    contexts, pending = _patch_quote_contexts(monkeypatch, [ValueError("invalid socket config")])
    st, err, action = opend_watchdog.get_global_state("127.0.0.1", 11111, retry_once=True)
    assert st is None and action == "fail_fast_config_error"
    assert opend_watchdog.classify_watchdog_result(st, err)[0] == "OPEND_API_ERROR"
    assert not pending and [c.closed for c in contexts] == [1]

    contexts2, pending2 = _patch_quote_contexts(monkeypatch, [ValueError("invalid socket config")])
    h_q = opend_watchdog.run_watchdog_check(required_capability="quote", retry_enabled=True)
    assert h_q.ok is False and h_q.error_code == "OPEND_API_ERROR" and h_q.retrycount is None
    assert not pending2 and [c.closed for c in contexts2] == [1]


def test_p2_2_nonstandard_terminals_and_same_bucket_replays_preserve_rc_counts_and_notify_failure(
    monkeypatch, tmp_path: Path
) -> None:
    from datetime import datetime, timedelta, timezone
    from src.application import tick_run_context

    cfg = _dual_account_cfg(include_quote=True)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime_root))

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_experience_request", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 11, 0, tzinfo=timezone.utc)

    # Sub-case A: --experience --no-send partial isolation preserves requested_account_count=2 and replay rc=2.
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "run_opend_watchdog",
        lambda **kw: (
            {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "sy down"}
            if kw["required_capability"] == "broker" and kw["port"] == 11112
            else {"ok": True}
        ),
    )

    def _sched_due(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {"should_run_scan": True, "should_notify": True, "in_run_window": True, "reason": "due"}
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=runtime_root / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=True, reason="due"),
                notify_decision_by_account={"lx": True},
                scan_decision_by_account={"lx": {"should_run": True, "scheduler_decision": d}},
                should_run_global=True,
                reason_global="due",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_due)
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_account_execution",
        lambda _req: TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={},
            scan_outcomes={"lx": True},
        ),
    )
    argv_exp = ["--config", str(cfg_path), "--accounts", "lx", "sy", "--market-config", "us", "--experience", "--no-send"]
    assert multi_account_tick.main(argv_exp) == 2
    assert multi_account_tick.main(argv_exp) == 2
    metrics_files = list((runtime_root / "output_runs").glob("*/state/tick_metrics.json"))
    assert len(metrics_files) == 1
    assert json.loads(metrics_files[0].read_text())["requested_account_count"] == 2

    # Sub-case B: shared quote failure & all-broker failure both preserve rc=2 on same-bucket replay.
    for idx, fail_fn in enumerate(
        [
            lambda **_kw: {"ok": False, "error_code": "OPEND_QOT_NOT_LOGINED", "message": "quote down"},
            lambda **kw: (
                {"ok": True}
                if kw["required_capability"] == "quote"
                else {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "all brokers down"}
            ),
        ],
        start=1,
    ):
        monkeypatch.setattr(
            multi_account_tick,
            "build_tick_idempotency_context",
            lambda *a, _dt=t0 + timedelta(minutes=idx), **kw: orig_build_ctx(*a, now_utc=_dt, **kw),
        )
        monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", fail_fn)
        argv_full = ["--config", str(cfg_path), "--accounts", "lx", "sy", "--market-config", "us", "--no-send"]
        assert multi_account_tick.main(argv_full) == 2
        assert multi_account_tick.main(argv_full) == 2

    # Sub-case C: notify exception records notify_failed=True and explicit rc in idempotency for replay.
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0 + timedelta(minutes=5), **kw),
    )
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_scheduler_context",
        lambda _req: _sched_due(_req),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(markets=("US",), sources={}, scan_outcomes_by_account={"lx": True}),
    )
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: (_ for _ in ()).throw(RuntimeError("notify exploded")),
    )
    argv_notify = ["--config", str(cfg_path), "--accounts", "lx", "--market-config", "us"]
    with pytest.raises(RuntimeError, match="notify exploded"):
        multi_account_tick.main(argv_notify)
    idem_files = sorted(
        (runtime_root / "output_shared/state/idempotency/tick_execution").glob("*.json"),
        key=lambda p: p.stat().st_mtime,
    )
    latest_idem = json.loads(idem_files[-1].read_text())
    assert latest_idem["rc"] == 2
    assert latest_idem["account_outcomes"][0]["account"] == "lx"
    assert latest_idem["account_outcomes"][0]["notify_failed"] is True
    assert multi_account_tick.main(argv_notify) == 2


@pytest.mark.parametrize("capability", ["quote", "both", "broker"])
def test_p2_3_close_exception_handled_consistently_across_quote_broker_and_both(
    monkeypatch, capability: str
) -> None:
    from src.infrastructure.fetch_control import _FetchControlTimeout

    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)

    if capability == "broker":
        class _BrokenCloseGateway:
            def close(self):
                raise RuntimeError("close boom")

        monkeypatch.setattr(futu_gateway, "build_ready_futu_broker_gateway", lambda **_kw: _BrokenCloseGateway())
        h_ok = opend_watchdog.run_watchdog_check(
            required_capability="broker", expected_account_ids=["111111"], retry_enabled=False,
        )
        assert h_ok.ok is True
        assert h_ok.cleanup_error and "close boom" in h_ok.cleanup_error

        # Control exception MUST NOT be masked by close() error.
        monkeypatch.setattr(opend_watchdog.time, "monotonic", lambda: 200.0)
        with pytest.raises(_FetchControlTimeout):
            opend_watchdog.run_watchdog_check(
                required_capability="broker",
                expected_account_ids=["111111"],
                deadline=199.0,
            )
    else:
        ready = {"program_status_type": "READY", "qot_logined": True, "trd_logined": True}

        class _BrokenCloseContext:
            def __init__(self, result):
                self._result = result

            def get_global_state(self):
                if isinstance(self._result, Exception):
                    raise self._result
                return self._result

            def close(self):
                raise RuntimeError("close boom")

        monkeypatch.setattr(
            futu_gateway,
            "build_futu_quote_context",
            lambda **_kw: _BrokenCloseContext((0, ready)),
        )
        h_ok = opend_watchdog.run_watchdog_check(required_capability=capability, retry_enabled=False)
        assert h_ok.ok is True
        assert h_ok.cleanup_error and "close boom" in h_ok.cleanup_error

        monkeypatch.setattr(
            futu_gateway,
            "build_futu_quote_context",
            lambda **_kw: _BrokenCloseContext(RuntimeError("OpenD trade not logged in")),
        )
        h_fail = opend_watchdog.run_watchdog_check(required_capability=capability, retry_enabled=False)
        assert h_fail.ok is False
        assert h_fail.error_code == "OPEND_TRD_NOT_LOGINED"
        assert h_fail.cleanup_error and "close boom" in h_fail.cleanup_error

        monkeypatch.setattr(
            futu_gateway,
            "build_futu_quote_context",
            lambda **_kw: _BrokenCloseContext(_FetchControlTimeout("cancelled")),
        )
        with pytest.raises(_FetchControlTimeout):
            opend_watchdog.run_watchdog_check(required_capability=capability, retry_enabled=False)


# ---------------------------------------------------------------------------
# R2 Regression Tests (P1-1 through P1-5 and P2-1 through P2-4)
# ---------------------------------------------------------------------------


def test_r2_p1_1_legacy_global_phone_verify_marker_not_cleared_by_subset_or_load_shed(
    tmp_path: Path, fake_runlog_factory
) -> None:
    """Legacy global marker must NOT be cleared by subset accounts or half-open load shedding."""
    cfg = _dual_account_cfg(include_quote=True)
    marker_path = opend_guard.opend_phone_verify_pending_path(tmp_path)
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(
        json.dumps({"pending": True, "detail": "old sy"}, ensure_ascii=False),
        encoding="utf-8",
    )
    quiet = lambda *a, **k: None

    # Sub-case A: subset --accounts lx with --opend-phone-verify-continue -> sy never probed.
    out_subset = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _g: accounts,
            run_opend_watchdog_fn=lambda **_kw: {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_subset.should_continue is True
    assert out_subset.return_code == 0
    assert opend_guard.is_opend_phone_verify_pending(tmp_path) is True

    # Sub-case B: half-open load-shedding narrows ["lx", "sy"] -> ["lx"].
    out_shed = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx", "sy"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True, "mode": "half_open"},
            apply_project_load_shed_fn=lambda accounts, _g: accounts[:1],
            run_opend_watchdog_fn=lambda **_kw: {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_shed.should_continue is True
    assert out_shed.accounts == ["lx"]
    assert opend_guard.is_opend_phone_verify_pending(tmp_path) is True

    # Sub-case C: full configured accounts ["lx", "sy"] without load shedding and all probes ok -> cleared.
    out_full = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx", "sy"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _g: accounts,
            run_opend_watchdog_fn=lambda **_kw: {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_full.should_continue is True
    assert out_full.return_code == 0
    assert opend_guard.is_opend_phone_verify_pending(tmp_path) is False


def test_r2_p1_2_single_alert_count_lock_oserror_fails_closed_without_sending(
    monkeypatch, tmp_path: Path, capsys, fake_runlog_factory
) -> None:
    """Only the first _alert_state_lock call raising OSError must fail-closed and never send alert."""
    cfg = _dual_account_cfg(include_quote=True, alert_threshold=3)
    real_lock = opend_guard._alert_state_lock
    lock_calls = {"n": 0}

    @contextmanager
    def _fail_first_lock(base: Path):
        lock_calls["n"] += 1
        if lock_calls["n"] == 1:
            raise OSError("transient count lock failure")
        with real_lock(base):
            yield

    monkeypatch.setattr(opend_guard, "_alert_state_lock", _fail_first_lock)
    report_calls: list[dict] = []
    monkeypatch.setattr(
        opend_guard,
        "report_system_failure",
        lambda **kw: report_calls.append(kw) or SimpleNamespace(status="confirmed"),
    )

    outcome = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=False,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory([]),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T12:00:00+00:00",
        audit_fn=lambda *a, **k: None,
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "sy down"}
            if kw["required_capability"] == "broker" and kw["port"] == 11112
            else {"ok": True}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": False,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=opend_guard.send_opend_alert,
        send_opend_recovery_notice=lambda *a, **k: False,
        state_repo=state_repo,
    )

    captured = capsys.readouterr()
    assert lock_calls["n"] == 1
    assert report_calls == []
    assert "OPEND_ALERT_INFRA_FAILED" in captured.err
    assert outcome.should_continue is True
    assert outcome.healthy_accounts == ("lx",)
    assert set(outcome.blocked_accounts) == {"sy"}


def test_r2_p1_3_control_exception_after_quote_ok_does_not_trigger_recovery_or_clear_claim(
    monkeypatch, tmp_path: Path, fake_runlog_factory
) -> None:
    """When quote passes then a broker probe raises _FetchControlTimeout, no recovery notice or claim reset."""
    from src.infrastructure.fetch_control import _FetchControlTimeout

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    # Pre-seed an active project-scoped quote failure + alert latch.
    assert opend_guard.record_opend_failure(tmp_path, scope="project") == 1
    assert opend_guard.should_send_opend_alert(tmp_path, "OPEND_QOT_NOT_LOGINED", scope="project") is True
    before_state = json.loads(opend_guard.opend_alert_rl_path(tmp_path).read_text(encoding="utf-8"))
    assert before_state["consecutive_fail_state"]["project"]["count"] == 1
    assert "project::OPEND_UNHEALTHY" in before_state["last_sent_utc_by_error"]

    recovery_calls: list[dict] = []
    monkeypatch.setattr(
        opend_guard,
        "report_system_recovery",
        lambda **kw: recovery_calls.append(kw) or SimpleNamespace(status="confirmed"),
    )

    def _quote_ok_then_timeout(**kwargs):
        if kwargs["required_capability"] == "quote":
            return {"ok": True}
        raise _FetchControlTimeout("parent deadline exceeded")

    with pytest.raises(_FetchControlTimeout):
        run_multi_tick_watchdog(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx", "sy"],
            no_send=False,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            safe_data_fn=lambda x: x,
            utc_now_fn=lambda: "2026-12-29T12:05:00+00:00",
            audit_fn=lambda *a, **k: None,
            on_guard_failure=lambda *a, **k: pytest.fail("must not record guard failure"),
            run_opend_watchdog=_quote_ok_then_timeout,
            parse_last_json_obj=lambda s: json.loads(s),
            classify_failure=lambda *_a, **_k: ("ERR_TIMEOUT", "timeout"),
            resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
            is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
            resolve_multi_tick_engine_entrypoint=lambda **_k: {},
            build_opend_unhealthy_execution_plan=lambda **kw: {
                "should_mark_phone_verify_pending": False,
                "alert_message_text": "",
                "alert_detail": "",
                "fallback_used": False,
            },
            mark_opend_phone_verify_pending=lambda *a, **k: pytest.fail("must not mark pending"),
            send_opend_alert=lambda *a, **k: pytest.fail("must not send alert"),
            send_opend_recovery_notice=opend_guard.send_opend_recovery_notice,
            state_repo=state_repo,
        )

    assert recovery_calls == []
    after_state = json.loads(opend_guard.opend_alert_rl_path(tmp_path).read_text(encoding="utf-8"))
    assert after_state["consecutive_fail_state"]["project"]["count"] == 1
    assert "project::OPEND_UNHEALTHY" in after_state["last_sent_utc_by_error"]
    assert not (tmp_path / "output_accounts/lx/state/last_run.json").exists()
    assert not (tmp_path / "output_accounts/sy/state/last_run.json").exists()


def test_r2_p1_4_real_cli_first_run_and_same_bucket_replay_consistent_receipts_and_rc(
    monkeypatch, tmp_path: Path
) -> None:
    """Real tick_cron -> cli.main -> execute_tick keeps identical rc, receipt & notify_failed across run 1 & replay."""
    from datetime import datetime, timedelta, timezone
    from src.application import tick_run_context
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime_root))
    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_due(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {"should_run_scan": True, "should_notify": True, "in_run_window": True, "reason": "due"}
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=runtime_root / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=True, reason="due"),
                notify_decision_by_account={"lx": True},
                scan_decision_by_account={"lx": {"should_run": True, "scheduler_decision": d}},
                should_run_global=True,
                reason_global="due",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_due)
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_account_execution",
        lambda _req: TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={"lx": "slot-1"},
            scan_outcomes={"lx": True},
        ),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(markets=("US",), sources={}, scan_outcomes_by_account={"lx": True}),
    )
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: (_ for _ in ()).throw(RuntimeError("notify exploded")),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            # Strip "./om" prefix -> invoke real cli.main(["run", "tick", ...]) -> execute_tick!
            cli_argv = list(command[1:])
            rc = cli_main.main(cli_argv)
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 13, 0, tzinfo=timezone.utc)

    cases = [
        ("single_lx_notify_error", ["lx"], lambda **_kw: {"ok": True}, {"lx": (True, True)}),
        (
            "sy_isolated_lx_notify_error",
            ["lx", "sy"],
            lambda **kw: (
                {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "sy down"}
                if kw["required_capability"] == "broker" and kw["port"] == 11112
                else {"ok": True}
            ),
            {"lx": (True, True), "sy": (False, False)},
        ),
        (
            "all_broker_fail",
            ["lx", "sy"],
            lambda **kw: (
                {"ok": True}
                if kw["required_capability"] == "quote"
                else {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "all brokers down"}
            ),
            {"lx": (False, False), "sy": (False, False)},
        ),
        (
            "shared_quote_fail",
            ["lx", "sy"],
            lambda **_kw: {"ok": False, "error_code": "OPEND_QOT_NOT_LOGINED", "message": "quote down"},
            {"lx": (False, False), "sy": (False, False)},
        ),
    ]

    for idx, (label, accounts, watchdog_fn, expected_map) in enumerate(cases):
        monkeypatch.setattr(
            multi_account_tick,
            "build_tick_idempotency_context",
            lambda *a, _dt=t0 + timedelta(minutes=idx * 5), **kw: orig_build_ctx(*a, now_utc=_dt, **kw),
        )
        monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", watchdog_fn)
        res1 = tick_cron.run_tick_cron(
            market="us",
            accounts=accounts,
            config_path=str(cfg_path),
            lock_path=str(tmp_path / f"tick_{label}.lock"),
            runtime_root=runtime_root,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        res2 = tick_cron.run_tick_cron(
            market="us",
            accounts=accounts,
            config_path=str(cfg_path),
            lock_path=str(tmp_path / f"tick_{label}.lock"),
            runtime_root=runtime_root,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res1["rc"] == 2, f"{label} run1 rc"
        assert res2["rc"] == 2, f"{label} run2 rc"
        receipt1 = json.loads(
            (runtime_root / "output_runs" / res1["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        receipt2 = json.loads(
            (runtime_root / "output_runs" / res2["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        assert receipt1["rc"] == receipt2["rc"] == 2, f"{label} receipt rc"
        for receipt in (receipt1, receipt2):
            by_acct = {row["account"]: (row["scan_ok"], row["notify_failed"]) for row in receipt["account_outcomes"]}
            assert by_acct == expected_map, f"{label} outcomes mismatch: {by_acct}"


def test_r2_p1_5_scoped_phone_verify_marker_consumers_and_shared_broker_owners(
    monkeypatch, tmp_path: Path, fake_runlog_factory
) -> None:
    """Scoped broker phone-verify marker must not pollute global incidents or unrelated markets, and must keep all shared owners."""
    from datetime import datetime, timezone
    from src.application import tick_run_context
    from src.application.agent_tools.runtime_status_impl import _tick_health_from_artifacts

    # Sub-case A: shared broker probe with two accounts retains BOTH owners in marker entries.
    shared_cfg = _dual_account_cfg(include_quote=True)
    shared_cfg["account_settings"]["sy"] = dict(shared_cfg["account_settings"]["lx"])
    shared_root = tmp_path / "shared_owners"
    shared_root.mkdir()
    run_multi_tick_watchdog(
        base=shared_root,
        base_cfg=shared_cfg,
        accounts=["lx", "sy"],
        no_send=True,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory([]),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T12:10:00+00:00",
        audit_fn=lambda *a, **k: None,
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": True}
            if kw["required_capability"] == "quote"
            else {"ok": False, "error_code": "OPEND_NEEDS_PHONE_VERIFY", "message": "phone verify"}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_NEEDS_PHONE_VERIFY", "OpenD 需要手机验证码登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": True,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=lambda *a, **k: False,
        send_opend_recovery_notice=lambda *a, **k: False,
        state_repo=state_repo,
    )
    shared_pending = opend_guard.read_opend_phone_verify_pending_state(shared_root)
    assert shared_pending["pending"] is True
    assert shared_pending["global_pending"] is False
    entry = next(iter(shared_pending["entries"].values()))
    assert entry["accounts"] == ["lx", "sy"]

    # Sub-case B: sy phone verify + --no-send -> incidents (run 1 & replay) have ONLY account='sy', never account=None.
    cfg = _dual_account_cfg(include_quote=True)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / "rt_nosend"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))
    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 14, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "run_opend_watchdog",
        lambda **kw: (
            {"ok": False, "error_code": "OPEND_NEEDS_PHONE_VERIFY", "message": "sy phone verify"}
            if kw["required_capability"] == "broker" and kw["port"] == 11112
            else {"ok": True}
        ),
    )

    def _sched_due(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {"should_run_scan": True, "should_notify": True, "in_run_window": True, "reason": "due"}
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=True, reason="due"),
                notify_decision_by_account={"lx": True},
                scan_decision_by_account={"lx": {"should_run": True, "scheduler_decision": d}},
                should_run_global=True,
                reason_global="due",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_due)
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_account_execution",
        lambda _req: TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={"lx": "slot-1"},
            scan_outcomes={"lx": True},
        ),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(markets=("US",), sources={}, scan_outcomes_by_account={"lx": True}),
    )
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: TickNotificationOutcome(
            sent_accounts=[], notify_failures=[], failure_source_confirmed_accounts=[],
            notify_summary={}, skip_reason="no_send",
        ),
    )

    def _run_in_process(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            idx = command.index("tick") + 1
            rc = multi_account_tick.main(list(command[idx:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    for _ in range(2):
        rc = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_nosend_pv.lock"),
            no_send=True,
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_in_process,
            preflight_config_fn=None,
            environ={},
        )
        assert rc == 2
        listed, _warnings, _meta = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        pv_items = [i for i in rows if i["error_code"] == "OPEND_NEEDS_PHONE_VERIFY"]
        assert pv_items
        assert all(i["account"] == "sy" for i in pv_items)
        assert not any(i["account"] is None for i in rows)
        assert not any(i["account"] == "lx" for i in rows)

    # Sub-case C: runtime_status _tick_health_from_artifacts does not mark an lx-only ok market failed for sy's scoped marker.
    state_dir = rt / "output_shared" / "state"
    current_dir = state_dir / "current"
    current_dir.mkdir(parents=True, exist_ok=True)
    (current_dir / "tick_cron_last_result.hk.current.json").write_text(
        json.dumps({"status": "ok", "event_at_utc": "2026-12-29T14:00:00+00:00"}),
        encoding="utf-8",
    )
    read_obj = lambda p: json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    hk_lx_only = _tick_health_from_artifacts(
        shared_state_dir=state_dir,
        market="hk",
        account_status={"lx": {"last_run": {"json": {"status": "ok"}}}},
        read_json_object_or_empty=read_obj,
    )
    assert hk_lx_only["status"] == "ok"
    hk_with_sy = _tick_health_from_artifacts(
        shared_state_dir=state_dir,
        market="hk",
        account_status={"lx": {}, "sy": {}},
        read_json_object_or_empty=read_obj,
    )
    assert hk_with_sy["status"] == "failed"
    assert hk_with_sy["reason_code"] == "OPEND_NEEDS_PHONE_VERIFY"


def test_r2_p2_1_clear_phone_verify_pending_rejects_top_level_version_mismatch(tmp_path: Path) -> None:
    """Mutating top-level version while keeping identical entry token must abort CAS deletion."""
    sy_scope = opend_guard.opend_probe_scope_id(
        capability="broker", host="127.0.0.1", port=11112, account_ids=("222222",), trd_env="REAL"
    )
    opend_guard.mark_opend_phone_verify_pending(
        tmp_path,
        detail="sy needs verify",
        scope_id=sy_scope,
        capability="broker",
        host="127.0.0.1",
        port=11112,
        trd_env="REAL",
        account_ids=("222222",),
        accounts=["sy"],
    )
    snap = opend_guard.read_opend_phone_verify_pending_state(tmp_path)
    old_version = snap["version"]
    same_token = snap["entries"][sy_scope]["token"]

    # Mutate ONLY top-level version on disk, preserving the same entry token.
    p = opend_guard.opend_phone_verify_pending_path(tmp_path)
    raw = json.loads(p.read_text(encoding="utf-8"))
    raw["version"] = "newer-top-level-version"
    p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    cleared = opend_guard.clear_opend_phone_verify_pending(
        tmp_path,
        verified_scope_ids={sy_scope},
        expected_version=old_version,
        expected_entry_tokens={sy_scope: same_token},
    )
    assert cleared is False
    assert p.exists()
    live = opend_guard.read_opend_phone_verify_pending_state(tmp_path)
    assert live["version"] == "newer-top-level-version"
    assert sy_scope in live["entries"]


def test_r2_p2_2_phone_verify_marker_lock_oserror_is_audited_and_does_not_block_healthy_account(
    monkeypatch, tmp_path: Path, fake_runlog_factory
) -> None:
    """Marker lock OSError must propagate to watchdog audit/runlog instead of being silently swallowed."""
    cfg = _dual_account_cfg(include_quote=True)

    @contextmanager
    def _broken_pv_lock(_base: Path):
        raise OSError("marker lock denied")
        yield  # pragma: no cover

    monkeypatch.setattr(opend_guard, "_phone_verify_pending_lock", _broken_pv_lock)

    with pytest.raises(OSError, match="marker lock denied"):
        opend_guard.mark_opend_phone_verify_pending(tmp_path, detail="sy phone verify")

    audits: list[tuple] = []
    events: list[dict] = []
    outcome = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=True,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T12:20:00+00:00",
        audit_fn=lambda *a, **k: audits.append((a, k)),
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": False, "error_code": "OPEND_NEEDS_PHONE_VERIFY", "message": "sy verify"}
            if kw["required_capability"] == "broker" and kw["port"] == 11112
            else {"ok": True}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_NEEDS_PHONE_VERIFY", "OpenD 需要手机验证码登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": True,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=lambda *a, **k: False,
        send_opend_recovery_notice=lambda *a, **k: False,
        state_repo=state_repo,
    )

    assert outcome.should_continue is True
    assert outcome.healthy_accounts == ("lx",)
    assert set(outcome.blocked_accounts) == {"sy"}
    assert any(
        a[:2] == ("write", "mark_opend_phone_verify_pending_failed") and k.get("account") == "sy"
        for a, k in audits
    )
    assert any(e.get("error_code") == "OPEND_PHONE_VERIFY_MARKER_WRITE_FAILED" for e in events)


def test_r2_p2_3_port_retry_loop_respects_monotonic_budget_and_passes_remaining_deadline(
    monkeypatch,
) -> None:
    """Port closed + tight monotonic budget must not exceed budget or drop deadline into broker probe."""
    # Sub-case A: clock=100.0, budget=0.25s, interval=3s -> sleeps 0.25s to 100.25, stops without extra port/broker call.
    clock = [100.0]
    monkeypatch.setattr(opend_watchdog.time, "monotonic", lambda: clock[0])

    def _fake_wait(seconds: float, *, deadline=None):
        clock[0] += float(seconds)

    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", _fake_wait)
    monkeypatch.setattr(opend_watchdog, "check_fetch_control", lambda _d=None: None)

    port_calls = {"n": 0}

    def _port_closed_initially(*_a, **_k):
        port_calls["n"] += 1
        return port_calls["n"] > 1

    monkeypatch.setattr(opend_watchdog, "port_open", _port_closed_initially)
    broker_calls: list[dict] = []
    monkeypatch.setattr(
        futu_gateway,
        "build_ready_futu_broker_gateway",
        lambda **kw: broker_calls.append(kw) or SimpleNamespace(close=lambda: None),
    )

    h_exhausted = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["111111"],
        retry_enabled=True,
        retry_interval_sec=3.0,
        retry_timeout_sec=0.25,
        success_threshold=1,
    )
    assert h_exhausted.ok is False
    assert h_exhausted.ports_open is False
    assert h_exhausted.error_code == "OPEND_PORT_CLOSED"
    assert port_calls["n"] == 1
    assert broker_calls == []

    # Sub-case B: port recovers at 100.10 within 0.50s budget -> broker probe receives remaining deadline 100.50.
    clock[0] = 100.0
    port_calls["n"] = 0
    broker_calls.clear()
    h_recovered = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["111111"],
        retry_enabled=True,
        retry_interval_sec=0.1,
        retry_timeout_sec=0.5,
        success_threshold=1,
    )
    assert h_recovered.ok is True
    assert len(broker_calls) == 1
    assert broker_calls[0].get("deadline") == pytest.approx(100.5)


def test_r2_p2_4_real_broker_futu_plugin_and_futu_gateway_preserve_original_and_close_errors(
    monkeypatch, caplog
) -> None:
    """Real broker-futu plugin and FutuGateway.close() must never mask original/control errors or swallow close errors."""
    import om_broker_futu
    from src.infrastructure.fetch_control import _FetchControlTimeout

    loaded_plugin_path = Path(str(om_broker_futu.__file__))
    repo_plugin_path = (
        Path(__file__).resolve().parents[1]
        / "plugins"
        / "broker-futu"
        / "src"
        / "om_broker_futu"
        / "__init__.py"
    )
    assert loaded_plugin_path.as_posix().endswith("om_broker_futu/__init__.py")
    assert loaded_plugin_path.read_text(encoding="utf-8") == repo_plugin_path.read_text(encoding="utf-8")
    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)

    # Sub-case A: real om_broker_futu plugin + gateway whose ensure_broker_ready fails AND close() raises OSError.
    class _FailingCloseGateway:
        def __init__(self, ready_exc: BaseException):
            self._ready_exc = ready_exc

        def ensure_broker_ready(self, **_kw):
            raise self._ready_exc

        def close(self):
            raise OSError("close boom")

    monkeypatch.setattr(
        futu_gateway,
        "build_futu_gateway",
        lambda **_kw: _FailingCloseGateway(RuntimeError("OpenD trade not logged in")),
    )
    h = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["111111"],
        retry_enabled=False,
    )
    assert h.ok is False
    assert h.error_code == "OPEND_TRD_NOT_LOGINED"
    assert h.cleanup_error is not None and "close boom" in h.cleanup_error

    # Sub-case B: real om_broker_futu plugin + _FetchControlTimeout must propagate unmasked when close() throws.
    monkeypatch.setattr(
        futu_gateway,
        "build_futu_gateway",
        lambda **_kw: _FailingCloseGateway(_FetchControlTimeout("cancelled")),
    )
    with pytest.raises(_FetchControlTimeout, match="cancelled"):
        opend_watchdog.run_watchdog_check(
            required_capability="broker",
            expected_account_ids=["111111"],
            retry_enabled=False,
        )

    # Sub-case C: real FutuGateway with underlying _trade_client whose close() raises OSError.
    class _ExplodingClient:
        def close(self):
            raise OSError("sdk close boom")

    backend = SimpleNamespace(_quote_client=None, _trade_client=_ExplodingClient())
    real_gw = futu_gateway.FutuGateway(client=None, backend=backend, host="127.0.0.1", port=11111)
    monkeypatch.setattr(
        real_gw,
        "ensure_broker_ready",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("OpenD trade not logged in")),
    )
    monkeypatch.setattr(futu_gateway, "build_futu_gateway", lambda **_kw: real_gw)
    with caplog.at_level("WARNING"):
        h_real_gw = opend_watchdog.run_watchdog_check(
            required_capability="broker",
            expected_account_ids=["111111"],
            retry_enabled=False,
        )
    assert h_real_gw.ok is False
    assert h_real_gw.error_code == "OPEND_TRD_NOT_LOGINED"
    assert real_gw.last_close_errors and "sdk close boom" in real_gw.last_close_errors[0]
    assert h_real_gw.cleanup_error is not None and "sdk close boom" in h_real_gw.cleanup_error
    assert any("sdk close boom" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# R3 Regression Tests (P1-1 through P1-3 and P2-1 through P2-2)
# ---------------------------------------------------------------------------


def test_r3_p1_1_legacy_global_phone_verify_marker_checks_unfiltered_config_and_lowercase_broker(
    tmp_path: Path, fake_runlog_factory
) -> None:
    """Legacy global marker must be validated against unfiltered request.base_cfg (all market quotes & lowercase broker)."""
    quiet = lambda *a, **k: None

    # Sub-case A: US quote 11111 + HK quote 11222 + lx/sy brokers (4 probes), run with market_config="us" -> misses 11222.
    rt_multi = tmp_path / "multi_market"
    rt_multi.mkdir()
    cfg_multi = _dual_account_cfg(include_quote=True)
    cfg_multi["symbols"] = [
        {"symbol": "NVDA", "broker": "US", "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111}},
        {"symbol": "00700.HK", "broker": "HK", "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11222}},
    ]
    marker_multi = opend_guard.opend_phone_verify_pending_path(rt_multi)
    marker_multi.parent.mkdir(parents=True, exist_ok=True)
    marker_multi.write_text(
        json.dumps({"pending": True, "detail": "old sy"}, ensure_ascii=False),
        encoding="utf-8",
    )
    probed_ports: list[tuple[str, int]] = []
    out_multi = run_tick_guard_flow(
        TickGuardRequest(
            base=rt_multi,
            base_cfg=cfg_multi,
            accounts=["lx", "sy"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _g: accounts,
            run_opend_watchdog_fn=lambda **kw: probed_ports.append((kw["required_capability"], kw["port"])) or {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_multi.should_continue is True
    assert ("quote", 11222) not in probed_ports
    assert opend_guard.is_opend_phone_verify_pending(rt_multi) is True

    # Sub-case B: lowercase broker="us" dropped by market_config="us" filter -> 0 quote probes run, marker MUST stay.
    rt_lower = tmp_path / "lower_broker"
    rt_lower.mkdir()
    cfg_lower = _dual_account_cfg(include_quote=True)
    cfg_lower["symbols"] = [
        {"symbol": "NVDA", "broker": "us", "fetch": {"source": "futu", "host": "127.0.0.1", "port": 11111}},
    ]
    marker_lower = opend_guard.opend_phone_verify_pending_path(rt_lower)
    marker_lower.parent.mkdir(parents=True, exist_ok=True)
    marker_lower.write_text(
        json.dumps({"pending": True, "detail": "old sy"}, ensure_ascii=False),
        encoding="utf-8",
    )
    lower_probes: list[tuple[str, int]] = []
    out_lower = run_tick_guard_flow(
        TickGuardRequest(
            base=rt_lower,
            base_cfg=cfg_lower,
            accounts=["lx", "sy"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _g: accounts,
            run_opend_watchdog_fn=lambda **kw: lower_probes.append((kw["required_capability"], kw["port"])) or {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_lower.should_continue is True
    assert not any(cap == "quote" for cap, _port in lower_probes)
    assert opend_guard.is_opend_phone_verify_pending(rt_lower) is True


@pytest.mark.parametrize("case", ["fresh_sy", "preseeded_sy_2", "preseeded_project_1_and_sy_2"])
def test_r3_p1_2_real_recovery_notice_path_fails_closed_on_first_alert_lock_oserror(
    monkeypatch, tmp_path: Path, capsys, fake_runlog_factory, case: str
) -> None:
    """With REAL send_opend_recovery_notice, a single first _alert_state_lock OSError must fail-closed with zero sends."""
    cfg = _dual_account_cfg(include_quote=True, alert_threshold=3)
    if case in {"preseeded_sy_2", "preseeded_project_1_and_sy_2"}:
        assert opend_guard.record_opend_failure(tmp_path, scope="account:sy") == 1
        assert opend_guard.record_opend_failure(tmp_path, scope="account:sy") == 2
    if case == "preseeded_project_1_and_sy_2":
        assert opend_guard.record_opend_failure(tmp_path, scope="project") == 1

    real_lock = opend_guard._alert_state_lock
    lock_calls = {"n": 0}

    @contextmanager
    def _fail_first_lock(base: Path):
        lock_calls["n"] += 1
        if lock_calls["n"] == 1:
            raise OSError("first lock failure")
        with real_lock(base):
            yield

    monkeypatch.setattr(opend_guard, "_alert_state_lock", _fail_first_lock)
    failure_reports: list[dict] = []
    monkeypatch.setattr(
        opend_guard,
        "report_system_failure",
        lambda **kw: failure_reports.append(kw) or SimpleNamespace(status="confirmed"),
    )
    monkeypatch.setattr(
        opend_guard,
        "report_system_recovery",
        lambda **_kw: SimpleNamespace(status="confirmed"),
    )

    events: list[dict] = []
    audits: list[tuple] = []
    outcome = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=False,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T15:00:00+00:00",
        audit_fn=lambda *a, **k: audits.append((a, k)),
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "sy down"}
            if kw["required_capability"] == "broker" and kw["port"] == 11112
            else {"ok": True}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": False,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=opend_guard.send_opend_alert,
        send_opend_recovery_notice=opend_guard.send_opend_recovery_notice,
        state_repo=state_repo,
    )

    captured = capsys.readouterr()
    assert lock_calls["n"] == 1
    assert failure_reports == []
    assert "OPEND_ALERT_INFRA_FAILED" in captured.err
    assert outcome.should_continue is True
    assert outcome.healthy_accounts == ("lx",)
    assert set(outcome.blocked_accounts) == {"sy"}
    if case == "preseeded_project_1_and_sy_2":
        assert any(e.get("error_code") == "OPEND_ALERT_INFRA_FAILED" for e in events)
        assert any(k.get("error_code") == "OPEND_ALERT_INFRA_FAILED" for _a, k in audits)


def test_r3_p1_3_half_open_load_shed_skips_sy_and_keeps_consistent_receipts_and_incidents(
    monkeypatch, tmp_path: Path
) -> None:
    """Real half_open load shedding marks shed sy as skipped (never scan_ok=False) and keeps receipts & incidents consistent across run 1 & replay."""
    from datetime import datetime, timedelta, timezone
    from src.application import tick_run_context
    from src.application.multi_tick.project_guard import project_guard_state_path
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["project_guard"] = {
        "enabled": True,
        "min_run_interval_sec": 0,
        "circuit_failure_threshold": 5,
        "circuit_window_sec": 300,
        "circuit_open_sec": 300,
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 16, 0, tzinfo=timezone.utc)

    # Case 1: half_open load-sheds sy; lx broker fails -> sy is skipped (NOT scan_ok=False), incidents blame ONLY lx.
    rt1 = tmp_path / "rt_half_open_broker_fail"
    rt1.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt1))
    pg1 = project_guard_state_path(rt1)
    pg1.parent.mkdir(parents=True, exist_ok=True)
    pg1.write_text(json.dumps({"state": "half_open"}), encoding="utf-8")
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )
    probed_case1: list[tuple[str, int]] = []
    monkeypatch.setattr(
        multi_account_tick,
        "run_opend_watchdog",
        lambda **kw: (
            probed_case1.append((kw["required_capability"], kw["port"]))
            or (
                {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "lx down"}
                if kw["required_capability"] == "broker"
                else {"ok": True}
            )
        ),
    )
    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_ho_1.lock"),
            runtime_root=rt1,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"case1 round {round_idx}"
        receipt_path = rt1 / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json"
        assert receipt_path.exists(), f"case1 round {round_idx} missing receipt"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["rc"] == 2
        assert receipt["accounts"] == ["lx", "sy"]
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is False
        assert by_acct["sy"]["scan_ok"] is None and by_acct["sy"].get("scan_status") == "skipped"
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt1, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "sy" for r in rows)
    assert ("broker", 11112) not in probed_case1

    # Case 2: half_open load-sheds sy; lx scans ok then notify raises RuntimeError -> run 1 & replay both keep valid receipt & blame ONLY lx.
    rt2 = tmp_path / "rt_half_open_notify_err"
    rt2.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt2))
    pg2 = project_guard_state_path(rt2)
    pg2.parent.mkdir(parents=True, exist_ok=True)
    pg2.write_text(json.dumps({"state": "half_open"}), encoding="utf-8")
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0 + timedelta(minutes=10), **kw),
    )
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})

    def _sched_due_lx(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {"should_run_scan": True, "should_notify": True, "in_run_window": True, "reason": "due"}
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt2 / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=True, reason="due"),
                notify_decision_by_account={"lx": True},
                scan_decision_by_account={"lx": {"should_run": True, "scheduler_decision": d}},
                should_run_global=True,
                reason_global="due",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_due_lx)
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_account_execution",
        lambda _req: TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={"lx": "slot-1"},
            scan_outcomes={"lx": True},
        ),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(markets=("US",), sources={}, scan_outcomes_by_account={"lx": True}),
    )
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: (_ for _ in ()).throw(RuntimeError("notify boom under half_open")),
    )
    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_ho_2.lock"),
            runtime_root=rt2,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"case2 round {round_idx}"
        receipt_path = rt2 / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json"
        assert receipt_path.exists(), f"case2 round {round_idx} missing receipt"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["rc"] == 2
        assert receipt["accounts"] == ["lx", "sy"]
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is True and by_acct["lx"]["notify_failed"] is True
        assert by_acct["sy"]["scan_ok"] is None and by_acct["sy"].get("scan_status") == "skipped"
        assert by_acct["sy"]["notify_failed"] is False
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt2, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "sy" for r in rows)


def test_r3_p2_1_config_error_exposes_fail_fast_action_while_preserving_api_error_code(
    monkeypatch,
) -> None:
    """Config errors preserve OPEND_API_ERROR and expose fail_fast_config_error for outer gates."""
    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)
    calls = {"n": 0}

    def _bad_socket_cfg(**_kw):
        calls["n"] += 1
        raise ValueError("invalid socket config")

    monkeypatch.setattr(futu_gateway, "build_futu_quote_context", _bad_socket_cfg)
    h = opend_watchdog.run_watchdog_check(
        required_capability="quote",
        retry_enabled=True,
        retry_interval_sec=0.01,
        retry_timeout_sec=5.0,
    )
    assert h.ok is False
    assert h.error_code == "OPEND_API_ERROR"
    assert h.action_taken == "fail_fast_config_error"
    assert calls["n"] == 1
    assert opend_watchdog.is_non_retryable_opend_watchdog_payload(h.to_payload()) is True
    assert opend_watchdog.is_non_retryable_opend_watchdog_payload(
        {"ok": False, "error_code": "OPEND_API_ERROR", "error": "temporary rpc timeout"}
    ) is False


def test_r3_p2_2_ensure_false_retry_false_closed_port_does_single_port_check(
    monkeypatch,
) -> None:
    """With ensure=False and retry_enabled=False, an initially closed port must return OPEND_PORT_CLOSED after 1 check."""
    port_calls = {"n": 0}

    def _closed_then_open(*_a, **_k):
        port_calls["n"] += 1
        return port_calls["n"] > 1

    gateway_calls = {"n": 0}
    monkeypatch.setattr(opend_watchdog, "port_open", _closed_then_open)
    monkeypatch.setattr(
        futu_gateway,
        "build_ready_futu_broker_gateway",
        lambda **_kw: gateway_calls.__setitem__("n", gateway_calls["n"] + 1) or SimpleNamespace(close=lambda: None),
    )

    h = opend_watchdog.run_watchdog_check(
        required_capability="broker",
        expected_account_ids=["111111"],
        ensure=False,
        retry_enabled=False,
    )
    assert h.ok is False
    assert h.ports_open is False
    assert h.error_code == "OPEND_PORT_CLOSED"
    assert port_calls["n"] == 1
    assert gateway_calls["n"] == 0


# ---------------------------------------------------------------------------
# R4 Regression Tests (P1-1 through P1-3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fail_on_lock_n", [1, 2])
def test_r4_p1_1_round_wide_alert_suppression_across_multiple_failing_accounts(
    monkeypatch, tmp_path: Path, capsys, fake_runlog_factory, fail_on_lock_n: int
) -> None:
    """Any alert lock OSError (1st or 2nd lock) must halt ALL remaining failure alerts in the round."""
    # Sub-case A: 2 accounts (lx & sy) both fail broker, threshold=1 -> fail on 1st or 2nd lock stops sy alert.
    rt_dual = tmp_path / f"dual_fail_lock_{fail_on_lock_n}"
    rt_dual.mkdir()
    cfg_dual = _dual_account_cfg(include_quote=True, alert_threshold=1)
    real_lock = opend_guard._alert_state_lock
    lock_calls = {"n": 0}

    @contextmanager
    def _fail_nth_lock(base: Path):
        lock_calls["n"] += 1
        if lock_calls["n"] == fail_on_lock_n:
            raise OSError(f"lock #{fail_on_lock_n} failed")
        with real_lock(base):
            yield

    monkeypatch.setattr(opend_guard, "_alert_state_lock", _fail_nth_lock)
    failure_reports: list[dict] = []
    monkeypatch.setattr(
        opend_guard,
        "report_system_failure",
        lambda **kw: failure_reports.append(kw) or SimpleNamespace(status="confirmed"),
    )

    events: list[dict] = []
    audits: list[tuple] = []
    outcome_dual = run_multi_tick_watchdog(
        base=rt_dual,
        base_cfg=cfg_dual,
        accounts=["lx", "sy"],
        no_send=False,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T17:00:00+00:00",
        audit_fn=lambda *a, **k: audits.append((a, k)),
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": True}
            if kw["required_capability"] == "quote"
            else {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "broker down"}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": False,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=opend_guard.send_opend_alert,
        send_opend_recovery_notice=opend_guard.send_opend_recovery_notice,
        state_repo=state_repo,
    )

    captured = capsys.readouterr()
    assert outcome_dual.should_continue is False
    assert failure_reports == []
    assert lock_calls["n"] == fail_on_lock_n
    assert "OPEND_ALERT_INFRA_FAILED" in captured.err
    assert any(a[:2] == ("notify", "send_opend_alert_failed") and k.get("error_code") == "OPEND_ALERT_INFRA_FAILED" for a, k in audits)
    assert any(a[:2] == ("alert", "opend_alert_suppressed_after_infra_failure") for a, _k in audits)
    assert (rt_dual / "output_accounts/lx/state/last_run.json").exists()
    assert (rt_dual / "output_accounts/sy/state/last_run.json").exists()

    # Sub-case B: 3 accounts (lx healthy, sy & zz fail, threshold=3 pre-seeded 2 each) -> zz suppressed, lx still runs.
    rt_tri = tmp_path / f"tri_fail_lock_{fail_on_lock_n}"
    rt_tri.mkdir()
    cfg_tri = _dual_account_cfg(include_quote=True, alert_threshold=3)
    cfg_tri["accounts"] = ["lx", "sy", "zz"]
    cfg_tri["account_settings"]["zz"] = {
        "type": "futu",
        "futu": {"account_id": "333333", "host": "127.0.0.1", "port": 11113, "trd_env": "REAL"},
    }
    monkeypatch.setattr(opend_guard, "_alert_state_lock", real_lock)
    for acct in ("sy", "zz"):
        assert opend_guard.record_opend_failure(rt_tri, scope=f"account:{acct}") == 1
        assert opend_guard.record_opend_failure(rt_tri, scope=f"account:{acct}") == 2

    lock_calls["n"] = 0
    monkeypatch.setattr(opend_guard, "_alert_state_lock", _fail_nth_lock)
    failure_reports.clear()
    events_tri: list[dict] = []
    audits_tri: list[tuple] = []
    outcome_tri = run_multi_tick_watchdog(
        base=rt_tri,
        base_cfg=cfg_tri,
        accounts=["lx", "sy", "zz"],
        no_send=False,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events_tri),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T17:05:00+00:00",
        audit_fn=lambda *a, **k: audits_tri.append((a, k)),
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "down"}
            if kw["required_capability"] == "broker" and kw["port"] in {11112, 11113}
            else {"ok": True}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": False,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=opend_guard.send_opend_alert,
        send_opend_recovery_notice=opend_guard.send_opend_recovery_notice,
        state_repo=state_repo,
    )
    assert outcome_tri.should_continue is True
    assert outcome_tri.healthy_accounts == ("lx",)
    assert set(outcome_tri.blocked_accounts) == {"sy", "zz"}
    assert failure_reports == []
    assert lock_calls["n"] == fail_on_lock_n
    assert any(a[:2] == ("alert", "opend_alert_suppressed_after_infra_failure") and k.get("account") == "zz" for a, k in audits_tri)
    assert (rt_tri / "output_accounts/sy/state/last_run.json").exists()
    assert (rt_tri / "output_accounts/zz/state/last_run.json").exists()


def test_r4_p1_1_recovery_lock_oserror_blocks_subsequent_lx_recovery_and_sy_alert(
    monkeypatch, tmp_path: Path, capsys, fake_runlog_factory
) -> None:
    """Pre-seeded project=1, lx=3, sy=2: first lock failing in project recovery must block BOTH lx recovery and sy alert."""
    cfg = _dual_account_cfg(include_quote=True, alert_threshold=3)
    assert opend_guard.record_opend_failure(tmp_path, scope="project") == 1
    for _ in range(3):
        opend_guard.record_opend_failure(tmp_path, scope="account:lx")
    for _ in range(2):
        opend_guard.record_opend_failure(tmp_path, scope="account:sy")

    real_lock = opend_guard._alert_state_lock
    lock_calls = {"n": 0}

    @contextmanager
    def _fail_first_lock(base: Path):
        lock_calls["n"] += 1
        if lock_calls["n"] == 1:
            raise OSError("first lock failed in project recovery")
        with real_lock(base):
            yield

    monkeypatch.setattr(opend_guard, "_alert_state_lock", _fail_first_lock)
    recovery_reports: list[dict] = []
    failure_reports: list[dict] = []
    monkeypatch.setattr(
        opend_guard,
        "report_system_recovery",
        lambda **kw: recovery_reports.append(kw) or SimpleNamespace(status="confirmed"),
    )
    monkeypatch.setattr(
        opend_guard,
        "report_system_failure",
        lambda **kw: failure_reports.append(kw) or SimpleNamespace(status="confirmed"),
    )

    events: list[dict] = []
    audits: list[tuple] = []
    outcome = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=False,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T17:10:00+00:00",
        audit_fn=lambda *a, **k: audits.append((a, k)),
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "sy down"}
            if kw["required_capability"] == "broker" and kw["port"] == 11112
            else {"ok": True}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": False,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=opend_guard.send_opend_alert,
        send_opend_recovery_notice=opend_guard.send_opend_recovery_notice,
        state_repo=state_repo,
    )

    captured = capsys.readouterr()
    assert lock_calls["n"] == 1
    assert recovery_reports == []
    assert failure_reports == []
    assert "OPEND_ALERT_INFRA_FAILED" in captured.err
    assert outcome.should_continue is True
    assert outcome.healthy_accounts == ("lx",)
    assert set(outcome.blocked_accounts) == {"sy"}
    assert (tmp_path / "output_accounts/sy/state/last_run.json").exists()
    assert any(a[:2] == ("alert", "opend_recovery_suppressed_after_infra_failure") and k.get("account") == "lx" for a, k in audits)
    assert any(a[:2] == ("alert", "opend_alert_suppressed_after_infra_failure") and k.get("account") == "sy" for a, k in audits)


def test_r4_p1_2_half_open_scheduler_failure_emits_consistent_receipt_rc_and_incidents(
    monkeypatch, tmp_path: Path
) -> None:
    """Real half_open load shedding + real build_tick_scheduler_context/run_scheduler_flow exception preserves rc=2, sy skipped receipt, and lx-only incidents across run 1 & replay."""
    from datetime import datetime, timezone
    from src.application import tick_run_context, tick_scheduler_context
    from src.application.multi_tick.project_guard import project_guard_state_path
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["project_guard"] = {
        "enabled": True,
        "min_run_interval_sec": 0,
        "circuit_failure_threshold": 5,
        "circuit_window_sec": 300,
        "circuit_open_sec": 300,
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / "rt_half_open_sched_fail"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))
    pg = project_guard_state_path(rt)
    pg.parent.mkdir(parents=True, exist_ok=True)
    pg.write_text(json.dumps({"state": "half_open"}), encoding="utf-8")

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    # Real build_tick_scheduler_context -> real resolve_market_run -> run_scheduler_flow raises RuntimeError.
    monkeypatch.setattr(
        multi_account_tick,
        "_is_trading_day_guard_for_market",
        lambda *_a, **_k: (True, "US"),
    )
    monkeypatch.setattr(
        tick_scheduler_context,
        "run_scheduler_flow",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("scheduler offline")),
    )

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 18, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_ho_sched.lock"),
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"round {round_idx} rc"
        receipt_path = rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json"
        assert receipt_path.exists(), f"round {round_idx} missing receipt"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["rc"] == 2
        assert receipt["accounts"] == ["lx", "sy"]
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is False
        assert by_acct["sy"]["scan_ok"] is None and by_acct["sy"].get("scan_status") == "skipped"
        assert by_acct["sy"]["notify_failed"] is False
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "sy" for r in rows)


def test_r4_p1_3_missing_broker_futu_plugin_keeps_legacy_global_phone_verify_marker(
    monkeypatch, tmp_path: Path, fake_runlog_factory
) -> None:
    """Missing broker-futu plugin allows quote-only run, but MUST NOT clear legacy global phone-verify marker."""
    from src.application import multi_tick_watchdog as mtw

    cfg = _dual_account_cfg(include_quote=True)
    marker_path = opend_guard.opend_phone_verify_pending_path(tmp_path)
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(
        json.dumps({"pending": True, "detail": "old sy"}, ensure_ascii=False),
        encoding="utf-8",
    )
    quiet = lambda *a, **k: None

    # Only market-opend installed; broker-futu absent -> quote probe passes, brokers skipped -> marker MUST stay.
    monkeypatch.setattr(mtw, "plugin_installed", lambda pid: pid == "market-opend")
    probed_without_plugin: list[tuple[str, int]] = []
    out_no_broker = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx", "sy"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _g: accounts,
            run_opend_watchdog_fn=lambda **kw: probed_without_plugin.append((kw["required_capability"], kw["port"])) or {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_no_broker.should_continue is True
    assert out_no_broker.return_code == 0
    assert probed_without_plugin == [("quote", 11111)]
    assert opend_guard.is_opend_phone_verify_pending(tmp_path) is True

    # Once broker-futu is installed and all 3 probes (quote + lx + sy) pass -> legacy global marker IS cleared.
    monkeypatch.setattr(mtw, "plugin_installed", lambda pid: pid in {"market-opend", "broker-futu"})
    probed_with_plugin: list[tuple[str, int]] = []
    out_full = run_tick_guard_flow(
        TickGuardRequest(
            base=tmp_path,
            base_cfg=cfg,
            accounts=["lx", "sy"],
            default_account="lx",
            market_config="us",
            no_send=True,
            opend_phone_verify_continue=True,
            vpy=tmp_path / "python",
            runlog=fake_runlog_factory([]),
            audit_helper=SimpleNamespace(audit=quiet, guard_mark_failure=quiet),
            complete_tick_idempotency_fn=quiet,
            admit_project_run_fn=lambda *a: {"allowed": True},
            apply_project_load_shed_fn=lambda accounts, _g: accounts,
            run_opend_watchdog_fn=lambda **kw: probed_with_plugin.append((kw["required_capability"], kw["port"])) or {"ok": True},
            send_opend_alert_fn=lambda *a, **k: False,
            send_opend_recovery_notice_fn=lambda *a, **k: False,
        )
    )
    assert out_full.should_continue is True
    assert out_full.return_code == 0
    assert set(probed_with_plugin) == {("quote", 11111), ("broker", 11111), ("broker", 11112)}
    assert opend_guard.is_opend_phone_verify_pending(tmp_path) is False


# ---------------------------------------------------------------------------
# R5 Regression Tests (P1-2, P2-1, P2-2)
# ---------------------------------------------------------------------------


def test_r5_p1_2_prepare_notification_and_blocked_delivery_attribute_exact_failed_accounts(
    monkeypatch, tmp_path: Path
) -> None:
    """Notification prepare exceptions and blocked-delivery outcomes must mark exact affected accounts as notify_failed=True across run 1 & replay."""
    from datetime import datetime, timedelta, timezone
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.application.multi_tick.project_guard import project_guard_state_path
    from src.application.scheduled_notification import PreparedPerAccountMessages
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["project_guard"] = {
        "enabled": True,
        "min_run_interval_sec": 0,
        "circuit_failure_threshold": 5,
        "circuit_window_sec": 300,
        "circuit_open_sec": 300,
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    def _make_sched(rt_dir: Path, *, should_run: bool):
        def _sched(_req):
            from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

            d = {
                "should_run_scan": should_run,
                "should_notify": True,
                "in_run_window": True,
                "reason": "due" if should_run else "already_scanned",
            }
            return TickSchedulerOutcome(
                should_continue=True,
                return_code=0,
                results=[],
                context=TickSchedulerContext(
                    markets_to_run=["US"],
                    scheduler_markets=["US"],
                    state_path=rt_dir / "scheduler_state.json",
                    scheduler_schedule_key="schedule",
                    scheduler_ms=2,
                    scheduler_decision=d,
                    scheduler_view=SimpleNamespace(should_run=should_run, should_notify=True, reason=d["reason"]),
                    notify_decision_by_account={"lx": True},
                    scan_decision_by_account={"lx": {"should_run": should_run, "scheduler_decision": d}},
                    should_run_global=should_run,
                    reason_global=d["reason"],
                ),
            )

        return _sched

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 19, 0, tzinfo=timezone.utc)

    # Case 1: sy broker-isolated; lx delivery_only _prepare_daily_brief_notification raises -> BOTH sy and lx attributed.
    rt1 = tmp_path / "rt_sy_isolated_lx_prep_err"
    rt1.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt1))
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "run_opend_watchdog",
        lambda **kw: (
            {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "sy down"}
            if kw["required_capability"] == "broker" and kw["port"] == 11112
            else {"ok": True}
        ),
    )
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _make_sched(rt1, should_run=False))
    monkeypatch.setattr(
        multi_account_tick,
        "_prepare_daily_brief_notification",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("prepare exploded")),
    )
    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_r5_1.lock"),
            runtime_root=rt1,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"case1 round {round_idx}"
        receipt = json.loads(
            (rt1 / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["sy"]["scan_ok"] is False
        assert by_acct["lx"]["notify_failed"] is True
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt1, config_key="us")
        tick_failed_accounts = {
            r["account"] for r in listed["incidents"] if r["error_code"] == "TICK_EXEC_FAILED"
        }
        assert {"lx", "sy"} <= tick_failed_accounts

    # Case 2a: half_open (sy load-shed) + delivery_only + _prepare_daily_brief_notification raises -> ONLY lx blamed.
    rt2a = tmp_path / "rt_ho_delivery_only_prep_err"
    rt2a.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt2a))
    pg2a = project_guard_state_path(rt2a)
    pg2a.parent.mkdir(parents=True, exist_ok=True)
    pg2a.write_text(json.dumps({"state": "half_open"}), encoding="utf-8")
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0 + timedelta(minutes=5), **kw),
    )
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _make_sched(rt2a, should_run=False))
    monkeypatch.setattr(
        multi_account_tick,
        "_prepare_daily_brief_notification",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("prepare delivery_only boom")),
    )
    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_r5_2a.lock"),
            runtime_root=rt2a,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"case2a round {round_idx}"
        receipt = json.loads(
            (rt2a / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["notify_failed"] is True
        assert by_acct["sy"]["scan_ok"] is None and by_acct["sy"].get("scan_status") == "skipped"
        assert by_acct["sy"]["notify_failed"] is False
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt2a, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "sy" for r in rows)

    # Case 2b: half_open (sy load-shed) + delivery_only + lx legacy AI payload blocked (real run_tick_notification_flow) -> ONLY lx blamed.
    rt2b = tmp_path / "rt_ho_delivery_only_legacy_blocked"
    rt2b.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt2b))
    pg2b = project_guard_state_path(rt2b)
    pg2b.parent.mkdir(parents=True, exist_ok=True)
    pg2b.write_text(json.dumps({"state": "half_open"}), encoding="utf-8")
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0 + timedelta(minutes=10), **kw),
    )
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _make_sched(rt2b, should_run=False))
    monkeypatch.setattr(
        multi_account_tick,
        "_prepare_daily_brief_notification",
        lambda *_a, **_k: tnf.DailyBriefNotificationPreparation(
            prepared_messages=PreparedPerAccountMessages(
                messages_by_account={},
                threshold_met=False,
                used_heartbeat=False,
                heartbeat_accounts=(),
            ),
            lifecycles_by_account={},
            delivery_keys_by_account={},
            markets=("US",),
            blocked_error_code="legacy_ai_payload_retired",
            blocked_accounts=("lx",),
        ),
    )
    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_r5_2b.lock"),
            runtime_root=rt2b,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"case2b round {round_idx}"
        receipt = json.loads(
            (rt2b / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["notify_failed"] is True
        assert by_acct["sy"]["scan_ok"] is None and by_acct["sy"].get("scan_status") == "skipped"
        assert by_acct["sy"]["notify_failed"] is False
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt2b, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "sy" for r in rows)

    # Case 2c: half_open (sy load-shed) + normal scan ok + _prepare_daily_brief_notification raises -> ONLY lx blamed.
    rt2c = tmp_path / "rt_ho_scan_ok_prep_err"
    rt2c.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt2c))
    pg2c = project_guard_state_path(rt2c)
    pg2c.parent.mkdir(parents=True, exist_ok=True)
    pg2c.write_text(json.dumps({"state": "half_open"}), encoding="utf-8")
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0 + timedelta(minutes=15), **kw),
    )
    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _make_sched(rt2c, should_run=True))
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_account_execution",
        lambda _req: TickAccountExecutionOutcome(
            results=[AccountResult("lx", True, False, "ok", "")],
            account_metrics=[{"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"}],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={"lx": "slot-1"},
            scan_outcomes={"lx": True},
        ),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(markets=("US",), sources={}, scan_outcomes_by_account={"lx": True}),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "_prepare_daily_brief_notification",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("prepare after scan boom")),
    )
    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_r5_2c.lock"),
            runtime_root=rt2c,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"case2c round {round_idx}"
        receipt = json.loads(
            (rt2c / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is True and by_acct["lx"]["notify_failed"] is True
        assert by_acct["sy"]["scan_ok"] is None and by_acct["sy"].get("scan_status") == "skipped"
        assert by_acct["sy"]["notify_failed"] is False
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt2c, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "sy" for r in rows)


def test_r5_p2_1_mixed_unsupported_failed_retry_preserves_rc_1_and_account_attribution_on_replay(
    monkeypatch, tmp_path: Path
) -> None:
    """Mixed delivery_only retry (lx blocked legacy AI, sy sent ok) must return rc=1 on BOTH run 1 and replay, blaming ONLY lx."""
    from datetime import datetime, timezone
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.application.scheduled_notification import PreparedPerAccountMessages
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / "rt_mixed_unsupported"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {"should_run_scan": False, "should_notify": True, "in_run_window": True, "reason": "already_scanned"}
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"lx": True, "sy": True},
                scan_decision_by_account={
                    "lx": {"should_run": False, "scheduler_decision": d},
                    "sy": {"should_run": False, "scheduler_decision": d},
                },
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)
    monkeypatch.setattr(
        multi_account_tick,
        "_prepare_daily_brief_notification",
        lambda *_a, **_k: tnf.DailyBriefNotificationPreparation(
            prepared_messages=PreparedPerAccountMessages(
                messages_by_account={"sy": "brief for sy"},
                threshold_met=True,
                used_heartbeat=False,
                heartbeat_accounts=(),
            ),
            lifecycles_by_account={
                "sy": {
                    "envelope": {
                        "delivery_kind": "fixed_report",
                        "delivery_key": "key-sy",
                        "source_digest": "digest-sy",
                        "message_sha256": "sha256-sy",
                        "status": "pending",
                        "attempt_count": 0,
                    },
                    "market": "US",
                    "market_trading_date": "2026-12-29",
                }
            },
            delivery_keys_by_account={"sy": "key-sy"},
            markets=("US",),
            blocked_error_code="legacy_ai_payload_retired",
            blocked_accounts=("lx",),
        ),
    )
    sent_count = {"n": 0}
    monkeypatch.setattr(
        tnf,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            send_fn=lambda **kw: sent_count.__setitem__("n", sent_count["n"] + 1)
            or {
                "ok": True,
                "command_ok": True,
                "delivery_confirmed": True,
                "returncode": 0,
                "message_id": "msg-sy-1",
                "idempotency_key": kw.get("idempotency_key", "key-sy"),
            },
            normalize_fn=lambda *, send_result: send_result,
            failure_stage="wechat_clawbot_message_send",
        ),
    )
    monkeypatch.setattr(
        tnf,
        "confirm_daily_decision_brief_delivery_v2",
        lambda **_kw: {"confirmed": True, "delivery_key": "key-sy"},
    )

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 20, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_r5_mixed.lock"),
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 1, f"round {round_idx} expected rc=1, got {res['rc']}"
        receipt = json.loads(
            (rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        assert receipt["rc"] == 1
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["notify_failed"] is True
        assert by_acct["sy"]["notify_failed"] is False
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "sy" for r in rows)
    assert sent_count["n"] == 1


def test_r5_p2_2_completion_receipt_oserror_keeps_rc_2_consistent_across_first_run_and_replay(
    monkeypatch, tmp_path: Path
) -> None:
    """When write_child_tick_completion raises OSError on run 1 (upgrading rc to 2), replay must return rc=2 without resending."""
    from datetime import datetime, timezone
    from src.application import tick_run_context
    from src.application.multi_tick.project_guard import project_guard_state_path
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["project_guard"] = {
        "enabled": True,
        "min_run_interval_sec": 0,
        "circuit_failure_threshold": 5,
        "circuit_window_sec": 300,
        "circuit_open_sec": 300,
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / "rt_receipt_oserror"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))
    pg = project_guard_state_path(rt)
    pg.parent.mkdir(parents=True, exist_ok=True)
    pg.write_text(json.dumps({"state": "half_open"}), encoding="utf-8")

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {"should_run_scan": False, "should_notify": True, "in_run_window": True, "reason": "already_scanned"}
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"lx": True},
                scan_decision_by_account={"lx": {"should_run": False, "scheduler_decision": d}},
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)
    monkeypatch.setattr(multi_account_tick, "_prepare_daily_brief_notification", lambda *_a, **_k: {})
    notify_calls = {"n": 0}
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_notification_flow",
        lambda _req: notify_calls.__setitem__("n", notify_calls["n"] + 1)
        or TickNotificationOutcome(
            sent_accounts=(),
            notify_failures=({"account": "lx", "status": "error", "error_code": "SEND_FAILED"},),
            notify_summary={"sent": 0, "failed": 1},
        ),
    )

    orig_write_completion = multi_account_tick.write_child_tick_completion
    write_attempts = {"n": 0}

    def _fail_first_write(**kwargs):
        write_attempts["n"] += 1
        if write_attempts["n"] == 1:
            raise OSError("disk full on receipt write")
        return orig_write_completion(**kwargs)

    monkeypatch.setattr(multi_account_tick, "write_child_tick_completion", _fail_first_write)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    res1 = tick_cron.run_tick_cron(
        market="us",
        accounts=["lx", "sy"],
        config_path=str(cfg_path),
        lock_path=str(tmp_path / "tick_r5_receipt_err.lock"),
        runtime_root=rt,
        cwd=tmp_path,
        run_cmd=_run_via_cli,
        preflight_config_fn=None,
        environ={},
        return_result=True,
    )
    assert res1["rc"] == 2
    assert not (rt / "output_runs" / res1["wrapper_run_id"] / "state" / "child_tick_completion.json").exists()

    res2 = tick_cron.run_tick_cron(
        market="us",
        accounts=["lx", "sy"],
        config_path=str(cfg_path),
        lock_path=str(tmp_path / "tick_r5_receipt_err.lock"),
        runtime_root=rt,
        cwd=tmp_path,
        run_cmd=_run_via_cli,
        preflight_config_fn=None,
        environ={},
        return_result=True,
    )
    assert res2["rc"] == 2
    assert notify_calls["n"] == 1
    receipt2 = json.loads(
        (rt / "output_runs" / res2["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
    )
    assert receipt2["rc"] == 2
    by_acct = {row["account"]: row for row in receipt2["account_outcomes"]}
    assert by_acct["lx"]["notify_failed"] is True
    assert by_acct["sy"]["scan_ok"] is None and by_acct["sy"].get("scan_status") == "skipped"
    assert by_acct["sy"]["notify_failed"] is False


# ---------------------------------------------------------------------------
# R6 Regression Tests (P1-1 through P1-3 and P2-1 through P2-2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("with_blocked_zz", [False, True])
def test_r6_p1_1_normal_scan_prepare_error_does_not_blame_scheduler_skipped_account(
    monkeypatch, tmp_path: Path, with_blocked_zz: bool
) -> None:
    """When lx scans and prepare fails while sy is scheduler-skipped (should_run=False), sy must stay skipped with notify_failed=False."""
    from datetime import datetime, timezone
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    accounts = ["lx", "sy"]
    if with_blocked_zz:
        accounts = ["lx", "sy", "zz"]
        cfg["accounts"] = list(accounts)
        cfg["account_settings"]["zz"] = {
            "type": "futu",
            "futu": {"account_id": "333333", "host": "127.0.0.1", "port": 11113, "trd_env": "REAL"},
        }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / f"rt_r6_p1_1_{'tri' if with_blocked_zz else 'dual'}"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "run_opend_watchdog",
        lambda **kw: (
            {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "zz down"}
            if with_blocked_zz and kw["required_capability"] == "broker" and kw["port"] == 11113
            else {"ok": True}
        ),
    )

    def _sched_lx_due_sy_skip(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d_due = {
            "should_run_scan": True,
            "should_notify": True,
            "in_run_window": True,
            "reason": "due",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        d_skip = {
            "should_run_scan": False,
            "should_notify": False,
            "in_run_window": True,
            "reason": "already_scanned",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d_due,
                scheduler_view=SimpleNamespace(should_run=True, should_notify=True, reason="due"),
                notify_decision_by_account={"lx": True, "sy": False},
                scan_decision_by_account={
                    "lx": {"should_run": True, "scheduler_decision": d_due},
                    "sy": {"should_run": False, "scheduler_decision": d_skip},
                },
                should_run_global=True,
                reason_global="due",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_lx_due_sy_skip)
    monkeypatch.setattr(
        multi_account_tick,
        "run_tick_account_execution",
        lambda _req: TickAccountExecutionOutcome(
            results=[
                AccountResult("lx", True, False, "ok", ""),
                AccountResult("sy", False, False, "scheduler_skipped", ""),
            ],
            account_metrics=[
                {"account": "lx", "ran_scan": True, "ran_pipeline": True, "scan_outcome": "ok"},
                {"account": "sy", "ran_scan": False, "ran_pipeline": False, "scan_outcome": "scheduler_skipped"},
            ],
            ran_any_pipeline=True,
            ran_pipeline_accounts=["lx"],
            scheduled_scan_targets_by_account={"lx": "2026-12-29T10:00:00-05:00"},
            scan_outcomes={"lx": True, "sy": None},
        ),
    )
    monkeypatch.setattr(
        multi_account_tick,
        "prepare_tick_briefs",
        lambda **_k: TickBriefPreparation(
            markets=("US",),
            sources={
                ("lx", "US"): {
                    "pipeline_reliable": True,
                    "brief": {"market_trading_date": "2026-12-29"},
                    "persisted": {"current_brief_digest": "digest-lx"},
                }
            },
            scan_outcomes_by_account={"lx": True},
        ),
    )
    # Fail inside real _prepare_daily_brief_notification at _daily_brief_delivery_read_scope for lx.
    read_scope_calls: list[str] = []

    def _boom_read_scope(_req, account, *_a, **_k):
        read_scope_calls.append(str(account))
        raise RuntimeError("read scope boom")

    monkeypatch.setattr(tnf, "_daily_brief_delivery_read_scope", _boom_read_scope)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 22, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=accounts,
            config_path=str(cfg_path),
            lock_path=str(tmp_path / f"tick_r6_p1_1_{with_blocked_zz}.lock"),
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"round {round_idx}"
        receipt = json.loads(
            (rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is True and by_acct["lx"]["notify_failed"] is True
        assert by_acct["sy"]["scan_ok"] is None and by_acct["sy"].get("scan_status") == "skipped"
        assert by_acct["sy"]["notify_failed"] is False
        if with_blocked_zz:
            assert by_acct["zz"]["scan_ok"] is False
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        tick_failed = {r["account"] for r in rows if r["error_code"] == "TICK_EXEC_FAILED"}
        expected_failed = {"lx", "zz"} if with_blocked_zz else {"lx"}
        assert tick_failed == expected_failed
        assert not any(r["account"] == "sy" for r in rows)
    assert read_scope_calls == ["lx"]


def test_r6_p1_2_alert_rate_limit_read_oserror_or_corrupt_json_never_overwrites_and_blocks_round_sends(
    monkeypatch, tmp_path: Path, capsys, fake_runlog_factory
) -> None:
    """OSError or corrupt JSON reading opend_alert_rate_limit.json must preserve file, log infra error, and block remaining OpenD sends."""
    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    real_read_text = Path.read_text

    # Case 1: existing state file + single read_text OSError on lx count read -> preserve file, 0 OpenD sends.
    rt1 = tmp_path / "case1_count_read_oserror"
    rt1.mkdir()
    rl1 = opend_guard.opend_alert_rl_path(rt1)
    rl1.parent.mkdir(parents=True, exist_ok=True)
    seed1 = json.dumps({"sentinel": "keep_me", "consecutive_fail_state": {"other": {"count": 5}}})
    rl1.write_text(seed1, encoding="utf-8")

    orig_record_failure = opend_guard._record_opend_failure_unlocked
    in_record_failure = {"active": False}
    injected_hits = {"n": 0}

    def _armed_record_failure(base: Path, scope: str) -> int:
        in_record_failure["active"] = True
        try:
            return orig_record_failure(base, scope)
        finally:
            in_record_failure["active"] = False

    def _fail_rl_read_in_record_failure(self: Path, *args, **kwargs):
        if self.resolve() == rl1.resolve() and in_record_failure["active"] and injected_hits["n"] == 0:
            injected_hits["n"] += 1
            raise OSError("transient read_text error inside locked count")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(opend_guard, "_record_opend_failure_unlocked", _armed_record_failure)
    monkeypatch.setattr(Path, "read_text", _fail_rl_read_in_record_failure)
    reports1: list[dict] = []
    monkeypatch.setattr(
        opend_guard,
        "report_system_failure",
        lambda **kw: reports1.append(kw) or "confirmed",
    )
    run_multi_tick_watchdog(
        base=rt1,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=False,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory([]),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T22:10:00+00:00",
        audit_fn=lambda *a, **k: None,
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": True}
            if kw["required_capability"] == "quote"
            else {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "down"}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": False,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=opend_guard.send_opend_alert,
        send_opend_recovery_notice=opend_guard.send_opend_recovery_notice,
        state_repo=state_repo,
    )
    monkeypatch.setattr(Path, "read_text", real_read_text)
    monkeypatch.setattr(opend_guard, "_record_opend_failure_unlocked", orig_record_failure)
    err1 = capsys.readouterr().err
    assert injected_hits["n"] == 1
    assert "OPEND_ALERT_INFRA_FAILED" in err1
    assert reports1 == []
    assert rl1.read_text(encoding="utf-8") == seed1

    # Case 2: lx confirmed, then post-send confirmation read throws OSError -> lx stays delivery_unknown, sy blocked!
    rt2 = tmp_path / "case2_confirm_read_oserror"
    rt2.mkdir()
    rl2 = opend_guard.opend_alert_rl_path(rt2)
    reports2: list[dict] = []
    confirm_read_armed = {"armed": False, "fired": False}

    def _report_and_arm(**kw):
        reports2.append(kw)
        confirm_read_armed["armed"] = True
        return "confirmed"

    def _fail_post_confirm_read(self: Path, *args, **kwargs):
        if self.resolve() == rl2.resolve() and confirm_read_armed["armed"] and not confirm_read_armed["fired"]:
            confirm_read_armed["fired"] = True
            raise OSError("confirm read_text boom")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(opend_guard, "report_system_failure", _report_and_arm)
    monkeypatch.setattr(Path, "read_text", _fail_post_confirm_read)
    run_multi_tick_watchdog(
        base=rt2,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=False,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory([]),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T22:15:00+00:00",
        audit_fn=lambda *a, **k: None,
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": True}
            if kw["required_capability"] == "quote"
            else {"ok": False, "error_code": "OPEND_TRD_NOT_LOGINED", "message": "down"}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": False,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=opend_guard.send_opend_alert,
        send_opend_recovery_notice=opend_guard.send_opend_recovery_notice,
        state_repo=state_repo,
    )
    monkeypatch.setattr(Path, "read_text", real_read_text)
    err2 = capsys.readouterr().err
    assert "OPEND_ALERT_INFRA_FAILED" in err2
    assert [r["account"] for r in reports2] == ["lx"]
    st2 = json.loads(rl2.read_text(encoding="utf-8"))
    assert st2["last_delivery_status_by_error"]["account:lx::OPEND_TRD_NOT_LOGINED"] == "delivery_unknown"

    # Case 3: shared quote failure with corrupt JSON -> original corrupt file NOT overwritten, 0 sends.
    rt3 = tmp_path / "case3_corrupt_json"
    rt3.mkdir()
    rl3 = opend_guard.opend_alert_rl_path(rt3)
    rl3.parent.mkdir(parents=True, exist_ok=True)
    rl3.write_text("{corrupt_json", encoding="utf-8")
    reports3: list[dict] = []
    monkeypatch.setattr(opend_guard, "report_system_failure", lambda **kw: reports3.append(kw) or "confirmed")
    run_multi_tick_watchdog(
        base=rt3,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=False,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory([]),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T22:20:00+00:00",
        audit_fn=lambda *a, **k: None,
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **_kw: {"ok": False, "error_code": "OPEND_QOT_NOT_LOGINED", "message": "quote down"},
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_QOT_NOT_LOGINED", "OpenD 行情未登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": False,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=opend_guard.send_opend_alert,
        send_opend_recovery_notice=opend_guard.send_opend_recovery_notice,
        state_repo=state_repo,
    )
    err3 = capsys.readouterr().err
    assert "OPEND_ALERT_INFRA_FAILED" in err3
    assert reports3 == []
    assert rl3.read_text(encoding="utf-8") == "{corrupt_json"


def test_r6_p1_3_phone_verify_marker_read_error_preserves_existing_sy_and_fails_closed(
    monkeypatch, tmp_path: Path, fake_runlog_factory
) -> None:
    """Single read_text OSError on opend_phone_verify_pending.json must preserve sy marker, audit error, and fail-closed on reads."""
    cfg = _dual_account_cfg(include_quote=True)
    sy_scope = opend_guard.opend_probe_scope_id(
        capability="broker", host="127.0.0.1", port=11112, account_ids=("222222",), trd_env="REAL"
    )
    opend_guard.mark_opend_phone_verify_pending(
        tmp_path,
        detail="sy pending",
        scope_id=sy_scope,
        capability="broker",
        host="127.0.0.1",
        port=11112,
        trd_env="REAL",
        account_ids=("222222",),
        accounts=["sy"],
    )
    marker_path = opend_guard.opend_phone_verify_pending_path(tmp_path)
    before_bytes = marker_path.read_bytes()

    real_read_text = Path.read_text
    hits = {"n": 0}

    def _fail_marker_read_once(self: Path, *args, **kwargs):
        if self.resolve() == marker_path.resolve():
            hits["n"] += 1
            if hits["n"] == 1:
                raise OSError("marker read_text failed")
        return real_read_text(self, *args, **kwargs)

    # Test fail-closed read_opend_phone_verify_pending_state / is_opend_phone_verify_pending on OSError.
    monkeypatch.setattr(Path, "read_text", _fail_marker_read_once)
    unreadable_st = opend_guard.read_opend_phone_verify_pending_state(tmp_path)
    assert unreadable_st["pending"] is True
    assert unreadable_st["global_pending"] is True
    assert unreadable_st["unreadable"] is True

    # Reset and test mark_opend_phone_verify_pending during watchdog lx failure preserves sy marker untouched.
    hits["n"] = 0
    audits: list[tuple] = []
    events: list[dict] = []
    outcome = run_multi_tick_watchdog(
        base=tmp_path,
        base_cfg=cfg,
        accounts=["lx", "sy"],
        no_send=True,
        vpy=tmp_path / "python",
        runlog=fake_runlog_factory(events),
        safe_data_fn=lambda x: x,
        utc_now_fn=lambda: "2026-12-29T22:25:00+00:00",
        audit_fn=lambda *a, **k: audits.append((a, k)),
        on_guard_failure=lambda *a, **k: None,
        run_opend_watchdog=lambda **kw: (
            {"ok": False, "error_code": "OPEND_NEEDS_PHONE_VERIFY", "message": "lx verify"}
            if kw["required_capability"] == "broker" and kw["port"] == 11111
            else {"ok": True}
        ),
        parse_last_json_obj=lambda s: json.loads(s),
        classify_failure=lambda *_a, **_k: ("OPEND_NEEDS_PHONE_VERIFY", "OpenD 需要手机验证码登录"),
        resolve_watchlist_config=lambda c: list(c.get("symbols") or c.get("watchlist") or []),
        is_futu_fetch_source=lambda src: str(src or "").lower() == "futu",
        resolve_multi_tick_engine_entrypoint=lambda **_k: {},
        build_opend_unhealthy_execution_plan=lambda **kw: {
            "should_mark_phone_verify_pending": True,
            "alert_message_text": kw.get("message_text", ""),
            "alert_detail": kw.get("detail_text", ""),
            "fallback_used": False,
        },
        mark_opend_phone_verify_pending=opend_guard.mark_opend_phone_verify_pending,
        send_opend_alert=lambda *a, **k: False,
        send_opend_recovery_notice=lambda *a, **k: False,
        state_repo=state_repo,
    )
    monkeypatch.setattr(Path, "read_text", real_read_text)
    assert outcome.should_continue is True
    assert outcome.healthy_accounts == ("sy",)
    assert marker_path.read_bytes() == before_bytes
    assert any(a[:2] == ("write", "mark_opend_phone_verify_pending_failed") and k.get("account") == "lx" for a, k in audits)
    assert any(e.get("error_code") == "OPEND_PHONE_VERIFY_MARKER_WRITE_FAILED" for e in events)

    # Corrupt JSON also fails closed on is_opend_phone_verify_pending and raises on clear_opend_phone_verify_pending.
    marker_path.write_text("{corrupt", encoding="utf-8")
    assert opend_guard.is_opend_phone_verify_pending(tmp_path) is True
    with pytest.raises(ValueError, match="malformed JSON"):
        opend_guard.clear_opend_phone_verify_pending(tmp_path, verified_scope_ids={sy_scope})
    assert marker_path.read_text(encoding="utf-8") == "{corrupt"


def test_r6_p2_1_incidents_scoped_phone_verify_intersects_market_configured_accounts(
    tmp_path: Path,
) -> None:
    """Scoped broker phone-verify marker for sy must NOT appear when querying HK config containing only lx."""
    rt = tmp_path / "rt_market_intersect"
    rt.mkdir()
    hk_cfg = _dual_account_cfg(include_quote=True)
    hk_cfg["accounts"] = ["lx"]
    hk_cfg_path = rt / "config.hk.json"
    hk_cfg_path.write_text(json.dumps(hk_cfg, ensure_ascii=False), encoding="utf-8")

    us_cfg = _dual_account_cfg(include_quote=True)
    us_cfg["accounts"] = ["sy"]
    us_cfg_path = rt / "config.us.json"
    us_cfg_path.write_text(json.dumps(us_cfg, ensure_ascii=False), encoding="utf-8")

    current_dir = rt / "output_shared" / "state" / "current"
    current_dir.mkdir(parents=True, exist_ok=True)
    for mkt, accts in (("hk", ["lx"]), ("us", ["sy"])):
        (current_dir / f"tick_cron_last_result.{mkt}.current.json").write_text(
            json.dumps({"status": "ok", "market": mkt, "accounts": accts, "event_at_utc": "2026-12-29T22:00:00+00:00"}),
            encoding="utf-8",
        )

    sy_scope = opend_guard.opend_probe_scope_id(
        capability="broker", host="127.0.0.1", port=11112, account_ids=("222222",), trd_env="REAL"
    )
    opend_guard.mark_opend_phone_verify_pending(
        rt,
        detail="sy needs verify",
        scope_id=sy_scope,
        capability="broker",
        host="127.0.0.1",
        port=11112,
        trd_env="REAL",
        account_ids=("222222",),
        accounts=["sy"],
    )

    hk_res, _, _ = incidents.list_incidents(
        repo_root=tmp_path, runtime_root=rt, config_key="hk", config_path=hk_cfg_path
    )
    assert hk_res["incidents"] == []

    us_res, _, _ = incidents.list_incidents(
        repo_root=tmp_path, runtime_root=rt, config_key="us", config_path=us_cfg_path
    )
    assert len(us_res["incidents"]) == 1
    assert us_res["incidents"][0]["error_code"] == "OPEND_NEEDS_PHONE_VERIFY"
    assert us_res["incidents"][0]["account"] == "sy"

    # Legacy global marker preserves global semantics across both HK and US.
    opend_guard.opend_phone_verify_pending_path(rt).write_text(
        json.dumps({"pending": True, "detail": "global verify"}),
        encoding="utf-8",
    )
    hk_global, _, _ = incidents.list_incidents(
        repo_root=tmp_path, runtime_root=rt, config_key="hk", config_path=hk_cfg_path
    )
    assert any(
        i["error_code"] == "OPEND_NEEDS_PHONE_VERIFY" and i["account"] is None
        for i in hk_global["incidents"]
    )


def test_r6_p2_2_tick_cron_sets_opend_login_state_only_for_matching_pending_account(
    monkeypatch, tmp_path: Path
) -> None:
    """When only sy has scoped phone-verify pending and lx fails notify prepare, lx's system_alerts entry must have opend_login_state='unknown'."""
    from datetime import datetime, timezone
    from src.application import tick_run_context
    from src.application.multi_tick.project_guard import project_guard_state_path
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["project_guard"] = {
        "enabled": True,
        "min_run_interval_sec": 0,
        "circuit_failure_threshold": 5,
        "circuit_window_sec": 300,
        "circuit_open_sec": 300,
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / "rt_r6_p2_2"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    # Seed half_open (only lx active) + scoped phone-verify pending ONLY for sy.
    pg = project_guard_state_path(rt)
    pg.parent.mkdir(parents=True, exist_ok=True)
    pg.write_text(json.dumps({"state": "half_open"}), encoding="utf-8")
    sy_scope = opend_guard.opend_probe_scope_id(
        capability="broker", host="127.0.0.1", port=11112, account_ids=("222222",), trd_env="REAL"
    )
    opend_guard.mark_opend_phone_verify_pending(
        rt,
        detail="sy needs verify",
        scope_id=sy_scope,
        capability="broker",
        host="127.0.0.1",
        port=11112,
        trd_env="REAL",
        account_ids=("222222",),
        accounts=["sy"],
    )

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {"should_run_scan": False, "should_notify": True, "in_run_window": True, "reason": "already_scanned"}
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"lx": True},
                scan_decision_by_account={"lx": {"should_run": False, "scheduler_decision": d}},
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)
    monkeypatch.setattr(
        multi_account_tick,
        "_prepare_daily_brief_notification",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("lx prepare boom")),
    )
    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 23, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    res = tick_cron.run_tick_cron(
        market="us",
        accounts=["lx", "sy"],
        config_path=str(cfg_path),
        lock_path=str(tmp_path / "tick_r6_p2_2.lock"),
        runtime_root=rt,
        cwd=tmp_path,
        run_cmd=_run_via_cli,
        preflight_config_fn=None,
        environ={},
        return_result=True,
    )
    assert res["rc"] == 2
    alerts_state = json.loads((rt / "output_shared" / "state" / "system_alerts.json").read_text(encoding="utf-8"))
    lx_entries = [v for v in alerts_state.values() if isinstance(v, dict) and v.get("account") == "lx"]
    assert lx_entries
    assert all(entry.get("opend_login_state") == "unknown" for entry in lx_entries)

    # Direct helper check: sy matches its scoped marker -> 'phone_verify_pending', lx -> 'unknown'.
    assert tick_cron._resolve_opend_login_state_for_accounts(rt, ["sy"]) == "phone_verify_pending"
    assert tick_cron._resolve_opend_login_state_for_accounts(rt, ["lx"]) == "unknown"


# ---------------------------------------------------------------------------
# R7 Regression Tests (P1-1, P1-2, P2-1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lx_skip_mode", ["no_envelope", "outside_window"])
def test_r7_p1_1_delivery_only_prepare_error_excludes_already_skipped_account(
    monkeypatch, tmp_path: Path, lx_skip_mode: str
) -> None:
    """In delivery_only, if lx cleanly skips (no envelope or outside window) and sy raises in read_scope, ONLY sy is blamed."""
    from datetime import datetime, timezone
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / f"rt_r7_p1_1_{lx_skip_mode}"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d_lx = {
            "should_run_scan": False,
            "should_notify": True,
            "in_run_window": (lx_skip_mode == "no_envelope"),
            "reason": "already_scanned",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        d_sy = {
            "should_run_scan": False,
            "should_notify": True,
            "in_run_window": True,
            "reason": "already_scanned",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d_sy,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"lx": True, "sy": True},
                scan_decision_by_account={
                    "lx": {"should_run": False, "scheduler_decision": d_lx},
                    "sy": {"should_run": False, "scheduler_decision": d_sy},
                },
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)

    orig_read_scope = tnf._daily_brief_delivery_read_scope
    read_scope_calls: list[str] = []

    def _read_scope_fail_sy(req, account, market, market_date):
        read_scope_calls.append(str(account))
        if str(account) == "sy":
            raise RuntimeError("sy delivery read scope exploded")
        return orig_read_scope(req, account, market, market_date)

    monkeypatch.setattr(tnf, "_daily_brief_delivery_read_scope", _read_scope_fail_sy)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 23, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / f"tick_r7_p1_1_{lx_skip_mode}.lock"),
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"round {round_idx}"
        receipt = json.loads(
            (rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is None and by_acct["lx"].get("scan_status") == "skipped"
        assert by_acct["lx"]["notify_failed"] is False
        assert by_acct["sy"]["notify_failed"] is True
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "sy" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "lx" for r in rows)

    expected_calls = ["lx", "sy"] if lx_skip_mode == "no_envelope" else ["sy"]
    assert read_scope_calls == expected_calls


def test_r7_p1_2_truncated_utf8_marker_fails_closed_and_does_not_crash_tick_cron(
    monkeypatch, tmp_path: Path
) -> None:
    """Truncated UTF-8 bytes in opend_phone_verify_pending.json must fail-closed and never crash tick_cron._record_failure."""
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / "rt_r7_utf8"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    truncated_bytes = b'{"pending":true,"detail":"\xe4\xb8'
    pv_path = opend_guard.opend_phone_verify_pending_path(rt)
    pv_path.parent.mkdir(parents=True, exist_ok=True)
    pv_path.write_bytes(truncated_bytes)

    # Read state and predicate fail closed without raising UnicodeDecodeError.
    st = opend_guard.read_opend_phone_verify_pending_state(rt)
    assert st["pending"] is True
    assert st["global_pending"] is True
    assert st["unreadable"] is True
    assert opend_guard.is_opend_phone_verify_pending(rt) is True

    # Strict write/clear preserves original bytes and raises OSError (not silent overwrite).
    with pytest.raises(OSError, match="unreadable"):
        opend_guard.mark_opend_phone_verify_pending(rt, detail="new detail")
    assert pv_path.read_bytes() == truncated_bytes

    # Alert rate limit with truncated UTF-8 also preserves bytes and raises OSError.
    rl_path = opend_guard.opend_alert_rl_path(rt)
    rl_path.write_bytes(truncated_bytes)
    with pytest.raises(OSError, match="unreadable"):
        opend_guard.record_opend_failure(rt, scope="project")
    assert rl_path.read_bytes() == truncated_bytes

    # Real tick_cron -> cli.main -> execute_tick must NOT crash in _record_failure and must report TICK_EXEC_FAILED.
    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    res = tick_cron.run_tick_cron(
        market="us",
        accounts=["lx", "sy"],
        config_path=str(cfg_path),
        lock_path=str(tmp_path / "tick_r7_utf8.lock"),
        runtime_root=rt,
        cwd=tmp_path,
        run_cmd=_run_via_cli,
        preflight_config_fn=None,
        environ={},
        return_result=True,
    )
    assert res["rc"] == 2
    assert pv_path.read_bytes() == truncated_bytes
    latest = json.loads((rt / "output_shared/state/current/tick_cron_last_result.us.current.json").read_text())
    assert latest["status"] == "failed"
    assert latest["error_code"] == "TICK_EXEC_FAILED"


def test_r7_p2_1_incidents_market_accounts_handles_string_account_config(
    tmp_path: Path,
) -> None:
    """String format `accounts: 'lx'` in config.hk.json must still filter out sy's scoped broker marker."""
    rt = tmp_path / "rt_r7_str_accounts"
    rt.mkdir()
    hk_cfg = _dual_account_cfg(include_quote=True)
    hk_cfg["accounts"] = "lx"
    hk_cfg_path = rt / "config.hk.json"
    hk_cfg_path.write_text(json.dumps(hk_cfg, ensure_ascii=False), encoding="utf-8")

    sy_scope = opend_guard.opend_probe_scope_id(
        capability="broker", host="127.0.0.1", port=11112, account_ids=("222222",), trd_env="REAL"
    )
    opend_guard.mark_opend_phone_verify_pending(
        rt,
        detail="sy needs verify",
        scope_id=sy_scope,
        capability="broker",
        host="127.0.0.1",
        port=11112,
        trd_env="REAL",
        account_ids=("222222",),
        accounts=["sy"],
    )

    hk_res, _, _ = incidents.list_incidents(
        repo_root=tmp_path, runtime_root=rt, config_key="hk", config_path=hk_cfg_path
    )
    assert hk_res["incidents"] == []


# ---------------------------------------------------------------------------
# R8 Regression Tests (P1: explicit routes delivery_only skip & no key leak)
# ---------------------------------------------------------------------------


def test_r8_p1_explicit_routes_delivery_only_skips_clean_empty_account_and_attributes_only_failing_account(
    monkeypatch, tmp_path: Path
) -> None:
    """Explicit routes delivery_only: lx completes both fanout+legacy reads with no pending work, sy raises in _daily_brief_day_fanouts -> only sy is blamed across round 1 and same-bucket replay, with zero internal key leakage."""
    from datetime import datetime, timezone
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["notifications"] = {
        "enabled": True,
        "routes": [
            {
                "id": "shared",
                "provider": "feishu_app",
                "target": "ou_shared",
                "accounts": ["lx", "sy"],
            }
        ],
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / "rt_r8_p1_explicit_routes"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {
            "should_run_scan": False,
            "should_notify": True,
            "in_run_window": True,
            "reason": "already_scanned",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"lx": True, "sy": True},
                scan_decision_by_account={
                    "lx": {"should_run": False, "scheduler_decision": dict(d)},
                    "sy": {"should_run": False, "scheduler_decision": dict(d)},
                },
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)

    orig_day_fanouts = tnf._daily_brief_day_fanouts
    orig_legacy = tnf.list_pending_legacy_daily_brief_deliveries
    day_fanout_calls: list[str] = []
    legacy_calls: list[str] = []

    def _day_fanouts_fail_sy(req, account, market, market_date):
        day_fanout_calls.append(str(account))
        if str(account) == "sy":
            raise RuntimeError("sy fanout read exploded")
        res = orig_day_fanouts(req, account, market, market_date)
        assert res == []
        return res

    def _legacy_spy(**kwargs):
        legacy_calls.append(str(kwargs.get("account")))
        res = orig_legacy(**kwargs)
        assert res == []
        return res

    monkeypatch.setattr(tnf, "_daily_brief_day_fanouts", _day_fanouts_fail_sy)
    monkeypatch.setattr(tnf, "list_pending_legacy_daily_brief_deliveries", _legacy_spy)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 23, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_r8_p1.lock"),
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"round {round_idx}"
        receipt = json.loads(
            (rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is None and by_acct["lx"].get("scan_status") == "skipped"
        assert by_acct["lx"]["notify_failed"] is False
        assert by_acct["sy"]["notify_failed"] is True
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "sy" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "lx" for r in rows)

    assert day_fanout_calls == ["lx", "sy"]
    assert legacy_calls == ["lx"]
    # Verify no internal scratch key leaked into any persisted runtime state/artifact.
    for artifact in rt.rglob("*.json*"):
        if artifact.is_file():
            assert "_delivery_prepare_skipped_accounts" not in artifact.read_text(encoding="utf-8", errors="ignore")


@pytest.mark.parametrize("mode", ["lx_has_pending_fanout", "lx_fails_legacy_read"])
def test_r8_p1_explicit_routes_delivery_only_preserves_attribution_when_pending_or_incomplete(
    monkeypatch, tmp_path: Path, mode: str
) -> None:
    """Explicit routes delivery_only: if lx actually has a pending fanout or fails its second (legacy) read, lx is NOT marked skipped and keeps failure attribution."""
    from datetime import datetime, timezone
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["notifications"] = {
        "enabled": True,
        "routes": [
            {
                "id": "shared",
                "provider": "feishu_app",
                "target": "ou_shared",
                "accounts": ["lx", "sy"],
            }
        ],
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / f"rt_r8_p1_{mode}"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {
            "should_run_scan": False,
            "should_notify": True,
            "in_run_window": True,
            "reason": "already_scanned",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"lx": True, "sy": True},
                scan_decision_by_account={
                    "lx": {"should_run": False, "scheduler_decision": dict(d)},
                    "sy": {"should_run": False, "scheduler_decision": dict(d)},
                },
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)

    def _fake_day_fanouts(_req, account, _market, _market_date):
        if str(account) == "lx" and mode == "lx_has_pending_fanout":
            return [{"fanout_id": "fanout-lx-1"}]
        if str(account) == "sy":
            raise RuntimeError("sy fanout read exploded")
        return []

    def _fake_legacy(**kwargs):
        if str(kwargs.get("account")) == "lx" and mode == "lx_fails_legacy_read":
            raise RuntimeError("lx legacy read exploded")
        return []

    monkeypatch.setattr(tnf, "_daily_brief_day_fanouts", _fake_day_fanouts)
    monkeypatch.setattr(tnf, "list_pending_legacy_daily_brief_deliveries", _fake_legacy)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 23, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    res = tick_cron.run_tick_cron(
        market="us",
        accounts=["lx", "sy"],
        config_path=str(cfg_path),
        lock_path=str(tmp_path / f"tick_r8_p1_{mode}.lock"),
        runtime_root=rt,
        cwd=tmp_path,
        run_cmd=_run_via_cli,
        preflight_config_fn=None,
        environ={},
        return_result=True,
    )
    assert res["rc"] == 2
    receipt = json.loads(
        (rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
    )
    by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
    assert by_acct["lx"]["notify_failed"] is True
    assert by_acct["sy"]["notify_failed"] is True
    for artifact in rt.rglob("*.json*"):
        if artifact.is_file():
            assert "_delivery_prepare_skipped_accounts" not in artifact.read_text(encoding="utf-8", errors="ignore")


# ---------------------------------------------------------------------------
# R9 Regression Tests (P1: explicit routes delivery_only confirmed vs unknown/partial)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lx_fanout_state", ["confirmed", "unknown", "partial"])
def test_r9_p1_explicit_routes_delivery_only_confirmed_snapshot_skipped_while_unknown_or_partial_blamed(
    monkeypatch, tmp_path: Path, lx_fanout_state: str
) -> None:
    """Explicit routes delivery_only:
    - lx has a real on-disk delivery_confirmed=True snapshot (has_retryable_children=False) and legacy=[] -> lx is skipped (notify_failed=False), only sy blamed across round 1 and same-bucket replay.
    - lx has a real on-disk delivery_unknown or partial snapshot (both have has_retryable_children=False, delivery_confirmed=False) -> lx MUST keep failure attribution (notify_failed=True) across round 1 and replay.
    """
    from datetime import datetime, timezone
    from src.application import notification_fanout as nf
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["notifications"] = {
        "enabled": True,
        "routes": [
            {
                "id": "shared",
                "provider": "feishu_app",
                "target": "ou_shared",
                "accounts": ["lx", "sy"],
            }
        ],
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / f"rt_r9_p1_{lx_fanout_state}"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    # Seed a genuine on-disk fanout snapshot for lx on US 2026-12-29.
    deliveries = [
        {
            "recipient": {
                "route_id": "shared",
                "provider": "feishu_app",
                "channel": "feishu_app",
                "target": "ou_shared",
                "identity_key": "feishu_app:ou_shared",
            },
            "message": "daily brief lx",
        }
    ]
    if lx_fanout_state == "partial":
        deliveries.append(
            {
                "recipient": {
                    "route_id": "backup",
                    "provider": "feishu_app",
                    "channel": "feishu_app",
                    "target": "ou_backup",
                    "identity_key": "feishu_app:ou_backup",
                },
                "message": "daily brief lx backup",
            }
        )
    prepared = nf.prepare_notification_fanout(
        base=rt,
        account="lx",
        logical_key="daily-brief:US:2026-12-29:fixed:10:00",
        deliveries=deliveries,
        retry_policy=nf.FanoutRetryPolicy(max_attempts=1, retry_delays_ms=()),
        now_ms=1_798_500_000_000,
    )

    def _dispatch_outcome(*, spec, idempotency_key):
        rid = spec["recipient"]["route_id"]
        ikey = spec["recipient"]["identity_key"]
        if lx_fanout_state == "confirmed":
            return {"delivery_confirmed": True, "outcome": "confirmed", "attribution_route_key": ikey}
        if lx_fanout_state == "unknown":
            return {"outcome": "unknown", "ambiguous_send": True}
        # partial: one confirmed, one unknown -> status='partial', delivery_confirmed=False, has_retryable_children=False
        if rid == "shared":
            return {"delivery_confirmed": True, "outcome": "confirmed", "attribution_route_key": ikey}
        return {"outcome": "unknown", "ambiguous_send": True}

    snapshot = nf.dispatch_notification_fanout(
        base=rt,
        fanout_id=prepared["fanout_id"],
        send_fn=_dispatch_outcome,
        now_ms=1_798_500_001_000,
    )
    assert snapshot["status"] == lx_fanout_state
    assert snapshot["has_retryable_children"] is False
    assert snapshot["delivery_confirmed"] is (lx_fanout_state == "confirmed")

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {
            "should_run_scan": False,
            "should_notify": True,
            "in_run_window": True,
            "reason": "already_scanned",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"lx": True, "sy": True},
                scan_decision_by_account={
                    "lx": {"should_run": False, "scheduler_decision": dict(d)},
                    "sy": {"should_run": False, "scheduler_decision": dict(d)},
                },
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)

    orig_day_fanouts = tnf._daily_brief_day_fanouts
    day_fanout_calls: list[str] = []

    def _day_fanouts_fail_sy(req, account, market, market_date):
        day_fanout_calls.append(str(account))
        if str(account) == "sy":
            raise RuntimeError("sy fanout read exploded")
        items = orig_day_fanouts(req, account, market, market_date)
        assert len(items) == 1
        assert items[0]["fanout_id"] == prepared["fanout_id"]
        assert items[0]["delivery_confirmed"] is (lx_fanout_state == "confirmed")
        return items

    monkeypatch.setattr(tnf, "_daily_brief_day_fanouts", _day_fanouts_fail_sy)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 23, 50, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    expect_lx_failed = lx_fanout_state != "confirmed"
    for round_idx in range(2):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=["lx", "sy"],
            config_path=str(cfg_path),
            lock_path=str(tmp_path / f"tick_r9_p1_{lx_fanout_state}.lock"),
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"round {round_idx}"
        receipt = json.loads(
            (rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is None and by_acct["lx"].get("scan_status") == "skipped"
        assert by_acct["lx"]["notify_failed"] is expect_lx_failed
        assert by_acct["sy"]["notify_failed"] is True
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "sy" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        if expect_lx_failed:
            assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        else:
            assert not any(r["account"] == "lx" for r in rows)

    assert day_fanout_calls == ["lx", "sy"]
    for artifact in rt.rglob("*.json*"):
        if artifact.is_file():
            assert "_delivery_prepare_skipped_accounts" not in artifact.read_text(encoding="utf-8", errors="ignore")


# ---------------------------------------------------------------------------
# R10 Regression Tests (P1-1 order-independent delivery_only; P1-2 mixed 2FA / login expired)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("round1_accounts", [["lx", "sy"], ["sy", "lx"]])
@pytest.mark.parametrize("lx_fanout_state", ["confirmed", "unknown", "partial"])
def test_r10_p1_1_explicit_routes_delivery_only_order_independent(
    monkeypatch, tmp_path: Path, round1_accounts: list[str], lx_fanout_state: str
) -> None:
    """Explicit routes delivery_only must be order-independent: even when failing sy precedes healthy confirmed lx ([sy, lx] then replay [lx, sy]), lx is verified read-only and skipped; unknown/partial still retain lx blame."""
    from datetime import datetime, timezone
    from src.application import notification_fanout as nf
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["notifications"] = {
        "enabled": True,
        "routes": [
            {
                "id": "shared",
                "provider": "feishu_app",
                "target": "ou_shared",
                "accounts": ["lx", "sy"],
            }
        ],
    }
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    order_tag = "_".join(round1_accounts)
    rt = tmp_path / f"rt_r10_p1_1_explicit_{order_tag}_{lx_fanout_state}"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    deliveries = [
        {
            "recipient": {
                "route_id": "shared",
                "provider": "feishu_app",
                "channel": "feishu_app",
                "target": "ou_shared",
                "identity_key": "feishu_app:ou_shared",
            },
            "message": "daily brief lx",
        }
    ]
    if lx_fanout_state == "partial":
        deliveries.append(
            {
                "recipient": {
                    "route_id": "backup",
                    "provider": "feishu_app",
                    "channel": "feishu_app",
                    "target": "ou_backup",
                    "identity_key": "feishu_app:ou_backup",
                },
                "message": "daily brief lx backup",
            }
        )
    prepared = nf.prepare_notification_fanout(
        base=rt,
        account="lx",
        logical_key="daily-brief:US:2026-12-29:fixed:10:00",
        deliveries=deliveries,
        retry_policy=nf.FanoutRetryPolicy(max_attempts=1, retry_delays_ms=()),
        now_ms=1_798_500_000_000,
    )

    def _dispatch_outcome(*, spec, idempotency_key):
        rid = spec["recipient"]["route_id"]
        ikey = spec["recipient"]["identity_key"]
        if lx_fanout_state == "confirmed":
            return {"delivery_confirmed": True, "outcome": "confirmed", "attribution_route_key": ikey}
        if lx_fanout_state == "unknown":
            return {"outcome": "unknown", "ambiguous_send": True}
        if rid == "shared":
            return {"delivery_confirmed": True, "outcome": "confirmed", "attribution_route_key": ikey}
        return {"outcome": "unknown", "ambiguous_send": True}

    snapshot = nf.dispatch_notification_fanout(
        base=rt,
        fanout_id=prepared["fanout_id"],
        send_fn=_dispatch_outcome,
        now_ms=1_798_500_001_000,
    )
    assert snapshot["status"] == lx_fanout_state
    assert snapshot["has_retryable_children"] is False

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {
            "should_run_scan": False,
            "should_notify": True,
            "in_run_window": True,
            "reason": "already_scanned",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"lx": True, "sy": True},
                scan_decision_by_account={
                    "lx": {"should_run": False, "scheduler_decision": dict(d)},
                    "sy": {"should_run": False, "scheduler_decision": dict(d)},
                },
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)

    orig_day_fanouts = tnf._daily_brief_day_fanouts
    day_fanout_calls: list[str] = []

    def _day_fanouts_fail_sy(req, account, market, market_date):
        day_fanout_calls.append(str(account))
        if str(account) == "sy":
            raise RuntimeError("sy fanout read exploded")
        return orig_day_fanouts(req, account, market, market_date)

    monkeypatch.setattr(tnf, "_daily_brief_day_fanouts", _day_fanouts_fail_sy)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 23, 52, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    expect_lx_failed = lx_fanout_state != "confirmed"
    round_orders = [list(round1_accounts), ["lx", "sy"]]
    for round_idx, accts in enumerate(round_orders):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=accts,
            config_path=str(cfg_path),
            lock_path=str(tmp_path / f"tick_r10_p1_1_{order_tag}_{lx_fanout_state}.lock"),
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"round {round_idx}"
        receipt = json.loads(
            (rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is None and by_acct["lx"].get("scan_status") == "skipped"
        assert by_acct["lx"]["notify_failed"] is expect_lx_failed
        assert by_acct["sy"]["notify_failed"] is True
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "sy" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        if expect_lx_failed:
            assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        else:
            assert not any(r["account"] == "lx" for r in rows)

    assert day_fanout_calls == list(round1_accounts)
    for artifact in rt.rglob("*.json*"):
        if artifact.is_file():
            assert "_delivery_prepare_skipped_accounts" not in artifact.read_text(encoding="utf-8", errors="ignore")


@pytest.mark.parametrize("round1_accounts", [["lx", "sy"], ["sy", "lx"]])
@pytest.mark.parametrize("lx_skip_mode", ["no_envelope", "outside_window"])
def test_r10_p1_1_non_explicit_routes_delivery_only_order_independent(
    monkeypatch, tmp_path: Path, round1_accounts: list[str], lx_skip_mode: str
) -> None:
    """Non-explicit routes delivery_only must also be order-independent: when sy precedes lx and fails in read_scope, lx is still read-only checked and skipped."""
    from datetime import datetime, timezone
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.interfaces.cli import main as cli_main

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    order_tag = "_".join(round1_accounts)
    rt = tmp_path / f"rt_r10_p1_1_legacy_{order_tag}_{lx_skip_mode}"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d_lx = {
            "should_run_scan": False,
            "should_notify": True,
            "in_run_window": (lx_skip_mode == "no_envelope"),
            "reason": "already_scanned",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        d_sy = {
            "should_run_scan": False,
            "should_notify": True,
            "in_run_window": True,
            "reason": "already_scanned",
            "market_trading_date": "2026-12-29",
            "now_market": "2026-12-29T10:00:00-05:00",
            "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d_sy,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"lx": True, "sy": True},
                scan_decision_by_account={
                    "lx": {"should_run": False, "scheduler_decision": d_lx},
                    "sy": {"should_run": False, "scheduler_decision": d_sy},
                },
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)

    orig_read_scope = tnf._daily_brief_delivery_read_scope
    read_scope_calls: list[str] = []

    def _read_scope_fail_sy(req, account, market, market_date):
        read_scope_calls.append(str(account))
        if str(account) == "sy":
            raise RuntimeError("sy delivery read scope exploded")
        return orig_read_scope(req, account, market, market_date)

    monkeypatch.setattr(tnf, "_daily_brief_delivery_read_scope", _read_scope_fail_sy)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 12, 29, 23, 55, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    round_orders = [list(round1_accounts), ["lx", "sy"]]
    for round_idx, accts in enumerate(round_orders):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=accts,
            config_path=str(cfg_path),
            lock_path=str(tmp_path / f"tick_r10_legacy_{order_tag}_{lx_skip_mode}.lock"),
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"round {round_idx}"
        receipt = json.loads(
            (rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["lx"]["scan_ok"] is None and by_acct["lx"].get("scan_status") == "skipped"
        assert by_acct["lx"]["notify_failed"] is False
        assert by_acct["sy"]["notify_failed"] is True
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "sy" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert not any(r["account"] == "lx" for r in rows)

    # When sy fails first ([sy, lx]), lx MUST NOT invoke the mutating _daily_brief_delivery_read_scope.
    expected_calls = (
        ["lx", "sy"]
        if (lx_skip_mode == "no_envelope" and round1_accounts == ["lx", "sy"])
        else ["sy"]
    )
    assert read_scope_calls == expected_calls


def test_r10_p1_2_mixed_2fa_and_login_expired_vs_transient_trade_not_logged_in(
    monkeypatch, tmp_path: Path
) -> None:
    """Real broker-futu + FutuGateway + opend_watchdog + service_upgrade gate:
    1) Mixed '2FA required: trade not logged in' -> OPEND_NEEDS_PHONE_VERIFY, 0 retries in broker & both, 1 attempt in service_upgrade.
    2) Pure '2FA required' / 'NEED_2FA' / 'MFA required' / 'NEED_PIC_VERIFY' / 'login expired' / 'session expired' / '登录密码被修改' / '登录已失效' -> hard non-retryable fail-fast (0 retries, 1 attempt in service_upgrade).
    3) Bare 'trade not logged in' (including FutuGateway's AUTH_EXPIRED wrapper and raw 'AUTH_EXPIRED: OpenD trade not logged in') -> stays transient OPEND_TRD_NOT_LOGINED and retries normally.
    """
    from src.application import service_upgrade
    from src.infrastructure import futu_gateway

    monkeypatch.setattr(opend_watchdog, "port_open", lambda *_a, **_k: True)
    monkeypatch.setattr(opend_watchdog, "wait_fetch_control", lambda *_a, **_k: None)

    def _run_real_broker_probe(fake_global_state_return):
        calls = {"n": 0}

        class _FakeTrade:
            def get_global_state(self):
                calls["n"] += 1
                return fake_global_state_return

            def get_acc_list(self):
                return (0, [])

            def close(self):
                return None

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                self._trade = _FakeTrade()

            def _trade_client(self, *args, **kwargs):
                return self._trade

            def close(self):
                return None

        def _fake_build_futu_gateway(**kwargs):
            gw = futu_gateway.FutuGateway(
                client=_FakeClient(),
                backend=SimpleNamespace(),
                host=kwargs.get("host", "127.0.0.1"),
                port=int(kwargs.get("port", 11111)),
            )
            gw._trade_client = lambda **_k: _FakeTrade()  # type: ignore[method-assign]
            return gw

        monkeypatch.setattr(futu_gateway, "build_futu_gateway", _fake_build_futu_gateway)
        health = opend_watchdog.run_watchdog_check(
            host="127.0.0.1",
            port=11111,
            ensure=False,
            retry_enabled=True,
            retry_interval_sec=1.0,
            retry_timeout_sec=10.0,
            required_capability="broker",
            expected_account_ids=["111111"],
            trd_env="REAL",
        )
        return health, calls["n"]

    def _run_real_both_probe(fake_global_state_return):
        calls = {"n": 0}

        class _FakeQuoteCtx:
            def get_global_state(self):
                calls["n"] += 1
                return fake_global_state_return

            def close(self):
                return None

        monkeypatch.setattr(futu_gateway, "build_futu_quote_context", lambda **_k: _FakeQuoteCtx())
        health = opend_watchdog.run_watchdog_check(
            host="127.0.0.1",
            port=11111,
            ensure=False,
            retry_enabled=True,
            retry_interval_sec=1.0,
            retry_timeout_sec=10.0,
            required_capability="both",
        )
        return health, calls["n"]

    def _run_upgrade_gate_for_payloads(payloads: list[dict]):
        import subprocess

        idx = {"i": 0}
        sleeps: list[float] = []
        now = {"t": 0.0}

        def _fake_run_cmd(cmd, **kwargs):
            if "src.infrastructure.opend_watchdog" not in cmd:
                return subprocess.CompletedProcess(cmd, 0, "ok", "")
            p = payloads[min(idx["i"], len(payloads) - 1)]
            idx["i"] += 1
            return subprocess.CompletedProcess(cmd, 0 if p.get("ok") else 2, json.dumps(p), "")

        def _fake_sleep(sec):
            sleeps.append(float(sec))
            now["t"] += float(sec)

        service = "options-monitor-opend-lx.service"
        profile = {
            "service_provider": "systemd",
            "services": [{"name": service}],
            "opend": {"services": [{"service_name": service, "host": "127.0.0.1", "port": 11111}]},
        }
        operations: list[dict] = []
        res = service_upgrade._post_upgrade_service_health(
            profile=profile,
            repo_root=tmp_path,
            run_cmd=_fake_run_cmd,
            operations=operations,
            monotonic_fn=lambda: now["t"],
            sleep_fn=_fake_sleep,
        )
        return res, idx["i"], sleeps

    # 1) Mixed "2FA required: trade not logged in" -> hard OPEND_NEEDS_PHONE_VERIFY, 0 retries in broker, both, and upgrade gate.
    h_broker_mixed, n_broker_mixed = _run_real_broker_probe((-1, "2FA required: trade not logged in"))
    assert h_broker_mixed.ok is False
    assert h_broker_mixed.error_code == "OPEND_NEEDS_PHONE_VERIFY"
    assert h_broker_mixed.action_taken == "fail_fast_phone_verify"
    assert n_broker_mixed == 1

    h_both_mixed, n_both_mixed = _run_real_both_probe((-1, "2FA required: trade not logged in"))
    assert h_both_mixed.ok is False
    assert h_both_mixed.error_code == "OPEND_NEEDS_PHONE_VERIFY"
    assert h_both_mixed.action_taken == "fail_fast_phone_verify"
    assert n_both_mixed == 1

    gate_mixed, attempts_mixed, sleeps_mixed = _run_upgrade_gate_for_payloads([h_both_mixed.to_payload()])
    assert gate_mixed["ok"] is False
    assert attempts_mixed == 1
    assert sleeps_mixed == []

    # 2) Pure hard-auth texts ("2FA required", "NEED_2FA", "two-factor", "MFA", "NEED_PIC_VERIFY", "login expired", "session expired", Chinese explicit texts).
    hard_cases = [
        ((-1, "2FA required"), "OPEND_NEEDS_PHONE_VERIFY"),
        ((-1, "NEED_2FA"), "OPEND_NEEDS_PHONE_VERIFY"),
        ((-1, "two-factor authentication required"), "OPEND_NEEDS_PHONE_VERIFY"),
        ((-1, "MFA verification required"), "OPEND_NEEDS_PHONE_VERIFY"),
        ((-1, "NEED_PIC_VERIFY"), "OPEND_NEEDS_PIC_VERIFY"),
        ((-1, "login expired"), "OPEND_LOGIN_INVALID"),
        ((-1, "session expired: trade not logged in"), "OPEND_LOGIN_INVALID"),
        ((-1, "登录密码被修改"), "OPEND_LOGIN_INVALID"),
        ((-1, "登录已失效"), "OPEND_LOGIN_INVALID"),
    ]
    for ret_pair, expected_code in hard_cases:
        hb, nb = _run_real_broker_probe(ret_pair)
        assert hb.error_code == expected_code, ret_pair
        assert nb == 1, f"broker should fail fast for {ret_pair}"
        ht, nt = _run_real_both_probe(ret_pair)
        assert ht.error_code == expected_code, ret_pair
        assert nt == 1, f"both should fail fast for {ret_pair}"
        gate_res, gate_attempts, gate_sleeps = _run_upgrade_gate_for_payloads([ht.to_payload()])
        assert gate_res["ok"] is False
        assert gate_attempts == 1
        assert gate_sleeps == []

    # 3) Bare "trade not logged in" (wrapped as FutuGatewayAuthExpiredError with code=AUTH_EXPIRED) MUST remain transient OPEND_TRD_NOT_LOGINED & retryable.
    h_trd_broker, n_trd_broker = _run_real_broker_probe((0, {"program_status_type": "READY", "trd_logined": False}))
    assert h_trd_broker.ok is False
    assert h_trd_broker.error_code == "OPEND_TRD_NOT_LOGINED"
    assert n_trd_broker == 3  # 1 initial + 2 bounded retries

    # Also verify raw "AUTH_EXPIRED: OpenD trade not logged in" stays OPEND_TRD_NOT_LOGINED (never forced to OPEND_LOGIN_INVALID).
    code_wrapped, _ = opend_watchdog.classify_watchdog_result(None, "AUTH_EXPIRED: OpenD trade not logged in")
    assert code_wrapped == "OPEND_TRD_NOT_LOGINED"
    assert opend_watchdog.is_non_retryable_opend_watchdog_payload(h_trd_broker.to_payload()) is False

    # And service_upgrade gate retries OPEND_TRD_NOT_LOGINED until recovery!
    gate_trd, attempts_trd, sleeps_trd = _run_upgrade_gate_for_payloads(
        [h_trd_broker.to_payload(), {"ok": True, "ports_open": True, "error_code": None}]
    )
    assert gate_trd["ok"] is True
    assert attempts_trd == 2
    assert len(sleeps_trd) == 1


@pytest.mark.parametrize("explicit_routes", [True, False])
def test_r10_p1_1_delivery_only_control_timeout_propagates_immediately(
    monkeypatch, tmp_path: Path, explicit_routes: bool
) -> None:
    """_FetchControlTimeout inside delivery_only prepare loop must propagate immediately without continuing to remaining accounts."""
    import sys
    from zoneinfo import ZoneInfo
    from src.application import tick_notification_flow as tnf
    from src.application.tick_brief_preparation import TickBriefPreparation
    from src.infrastructure.fetch_control import _FetchControlTimeout

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    if explicit_routes:
        cfg["notifications"] = {
            "enabled": True,
            "routes": [
                {
                    "id": "shared",
                    "provider": "feishu_app",
                    "target": "ou_shared",
                    "accounts": ["sy", "lx"],
                }
            ],
        }
    else:
        cfg["notifications"] = {"enabled": True}

    rt = tmp_path / f"rt_r10_ctrl_{explicit_routes}"
    rt.mkdir()
    d = {
        "should_run_scan": False,
        "should_notify": True,
        "in_run_window": True,
        "reason": "already_scanned",
        "market_trading_date": "2026-12-29",
        "now_market": "2026-12-29T10:00:00-05:00",
        "scheduled_scan_target_market": "2026-12-29T10:00:00-05:00",
    }
    visited: list[str] = []

    if explicit_routes:
        def _boom_ctrl(_req, account, _market, _date):
            visited.append(str(account))
            raise _FetchControlTimeout("cancelled during fanout read")

        monkeypatch.setattr(tnf, "_daily_brief_day_fanouts", _boom_ctrl)
    else:
        def _boom_ctrl_scope(_req, account, _market, _date):
            visited.append(str(account))
            raise _FetchControlTimeout("cancelled during read_scope")

        monkeypatch.setattr(tnf, "_daily_brief_delivery_read_scope", _boom_ctrl_scope)

    req = tnf.TickNotificationRequest(
        base=rt,
        cfg_path=rt / "config.us.json",
        state_path=rt / "scheduler_state.json",
        scheduler_schedule_key="schedule",
        base_cfg=cfg,
        run_id="r10-ctrl",
        runlog=SimpleNamespace(safe_event=lambda *a, **k: None),
        results=[],
        tick_metrics={},
        no_send=False,
        bj_tz=ZoneInfo("Asia/Shanghai"),
        audit_helper=SimpleNamespace(audit=lambda *a, **k: None),
        vpy=Path(sys.executable),
        markets_to_run=("US",),
        scheduler_markets=("US",),
        scheduler_decision=d,
        account_ids=("sy", "lx"),
        scheduler_decisions_by_account={"sy": dict(d), "lx": dict(d)},
        delivery_only=True,
        trigger_kind="scheduled",
    )
    with pytest.raises(_FetchControlTimeout):
        tnf._prepare_daily_brief_notification(
            req,
            brief_preparation=TickBriefPreparation(markets=("US",), sources={}, scan_outcomes_by_account={}),
        )
    assert visited == ["sy"]


# ---------------------------------------------------------------------------
# R11 Regression Test (P1-1: non-explicit delivery_only read-only pass must
# never mutate lx's pending recovery state on disk even at utc_now == CUTOFF)
# ---------------------------------------------------------------------------


def test_r11_p1_1_non_explicit_delivery_only_preserves_pending_recovery_file_bytes_and_attribution(
    monkeypatch, tmp_path: Path
) -> None:
    """When order is [sy, lx], sy raises in _daily_brief_delivery_read_scope, and lx has a real pending recovery record at utc_now == CUTOFF with no_send=False:
    - lx MUST NOT invoke mutating _daily_brief_delivery_read_scope;
    - lx's on-disk recovery delivery state file bytes and SHA-256 MUST be 100% unchanged and status MUST remain 'pending';
    - lx MUST NOT be mis-skipped (retains notify_failed=True and TICK_EXEC_FAILED across round 1 and same-bucket replay).
    """
    import hashlib
    from datetime import datetime, timezone
    from src.application import daily_decision_brief_repository as brief_repo
    from src.application import tick_notification_flow as tnf
    from src.application import tick_run_context
    from src.interfaces.cli import main as cli_main

    market_date = "2026-07-21"
    fixed_target = "2026-07-21T10:00:00-04:00"
    cutoff_utc = "2026-07-21T15:00:00+00:00"
    fail_time_utc = "2026-07-21T14:00:30+00:00"
    bind_time_utc = "2026-07-21T14:30:30+00:00"

    cfg = _dual_account_cfg(include_quote=True, alert_threshold=1)
    cfg["notifications"] = {"enabled": True}
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    rt = tmp_path / "rt_r11_p1_1"
    rt.mkdir()
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(rt))

    # Seed a genuine confirmed fixed_failure + successful brief + pending recovery record on disk for lx.
    fail_src_path = rt / "output_runs" / "r11-fail" / "failure_source.json"
    fail_src_path.parent.mkdir(parents=True, exist_ok=True)
    fail_src_bytes = b'{"status":"failed","reason":"scan_failed"}'
    fail_src_path.write_bytes(fail_src_bytes)
    failure_digest = hashlib.sha256(fail_src_bytes).hexdigest()
    route_key_sha = hashlib.sha256(b"feishu_app:ou_lx").hexdigest()
    prepared_fail = brief_repo.prepare_daily_decision_brief_delivery(
        base=rt,
        account="lx",
        market="US",
        market_trading_date=market_date,
        run_id="r11-fail",
        delivery_kind="fixed_failure",
        source_kind="scan_failure",
        revision=None,
        source_digest=failure_digest,
        source_reference="output_runs/r11-fail/failure_source.json",
        scheduled_target_market=fixed_target,
        candidate_identities=[],
        rendered_message="fixed failure notice",
        render_context={"attribution_route_key": route_key_sha},
        prepared_at_utc=fail_time_utc,
    )
    fail_env = prepared_fail["envelope"]
    from src.application.notification_delivery_adapter import build_notification_transport_key

    brief_repo.confirm_daily_decision_brief_delivery_v2(
        base=rt,
        account="lx",
        market="US",
        market_trading_date=market_date,
        delivery_key=fail_env["delivery_key"],
        source_digest=fail_env["source_digest"],
        message_sha256=fail_env["message_sha256"],
        transport_idempotency_key=build_notification_transport_key(fail_env["delivery_key"]),
        confirmed_at_utc=fail_time_utc,
        attribution_route_key=route_key_sha,
    )
    success_brief = {
        "schema_version": "daily_decision_brief.v1",
        "market": "US",
        "market_trading_date": market_date,
        "account": "lx",
        "revision": 1,
        "run_id": "r11-ok",
        "generated_at_utc": bind_time_utc,
        "data_as_of_utc": bind_time_utc,
        "valid_until_utc": "2026-07-21T20:00:00+00:00",
        "status": "ready",
        "actionability": "live_actionable",
        "strategy_summary": "ok",
        "actions": [],
        "positions": [],
        "capacity": {"sell_put": {"contracts_available": 1}},
        "funds": {
            "cash_total_by_currency": {"USD": 100_000.0},
            "option_opening_available_by_currency": {"USD": 60_000.0},
            "available": True,
            "reason": "ok",
        },
        "candidates": {"sell_put": [], "covered_call": [], "combo_yield": []},
        "rejections": {},
        "events": [],
        "data_gaps": [],
        "source_artifacts": [],
    }
    persisted = brief_repo.persist_daily_decision_brief_success(base=rt, brief=success_brief)
    bound = brief_repo.bind_daily_decision_brief_recovery_report(
        base=rt,
        account="lx",
        market="US",
        market_trading_date=market_date,
        scheduled_target_market=fixed_target,
        cutoff_utc=cutoff_utc,
        revision=int(persisted["current_revision"]),
        brief_digest=str(persisted["current_brief_digest"]),
        candidate_identities=[],
        now_utc=bind_time_utc,
    )
    assert bound["available"] is True
    assert bound["recovery"]["status"] == "pending"

    delivery_path = brief_repo._delivery_path(rt, "lx", "US")
    assert delivery_path.exists()
    before_bytes = delivery_path.read_bytes()
    before_sha256 = hashlib.sha256(before_bytes).hexdigest()

    # Freeze clock to exact CUTOFF (utc_now == cutoff_utc) where _daily_brief_delivery_read_scope WOULD expire the record!
    monkeypatch.setattr(tnf, "utc_now", lambda: cutoff_utc)
    monkeypatch.setattr(brief_repo, "_utc_now_iso", lambda: cutoff_utc)

    monkeypatch.setattr(multi_account_tick, "resolve_config_contract", lambda *a, **k: {})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_canonical_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_identity", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_schedule_matches_market", lambda *a, **k: {"market": "us"})
    monkeypatch.setattr(multi_account_tick, "ensure_runtime_config_freshness", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "validate_retired_symbol_worker_config", lambda *a, **k: None)
    monkeypatch.setattr(multi_account_tick, "admit_project_run", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(multi_account_tick, "publish_runtime_portfolio_snapshot_shadows", lambda **_k: None)
    monkeypatch.setattr(multi_account_tick, "run_opend_watchdog", lambda **_kw: {"ok": True})
    monkeypatch.setattr(
        system_alerts,
        "select_notification_delivery_adapter",
        lambda _provider: SimpleNamespace(
            is_configured=lambda _cfg: True,
            send=lambda **_kw: SimpleNamespace(ok=True, status="confirmed", detail="ok"),
        ),
    )

    def _sched_delivery_only(_req):
        from src.application.tick_scheduler_context import TickSchedulerContext, TickSchedulerOutcome

        d = {
            "should_run_scan": False,
            "should_notify": True,
            "in_run_window": True,
            "reason": "already_scanned",
            "market_trading_date": market_date,
            "now_market": "2026-07-21T11:00:00-04:00",
            "scheduled_scan_target_market": "2026-07-21T11:00:00-04:00",
        }
        return TickSchedulerOutcome(
            should_continue=True,
            return_code=0,
            results=[],
            context=TickSchedulerContext(
                markets_to_run=["US"],
                scheduler_markets=["US"],
                state_path=rt / "scheduler_state.json",
                scheduler_schedule_key="schedule",
                scheduler_ms=2,
                scheduler_decision=d,
                scheduler_view=SimpleNamespace(should_run=False, should_notify=True, reason="already_scanned"),
                notify_decision_by_account={"sy": True, "lx": True},
                scan_decision_by_account={
                    "sy": {"should_run": False, "scheduler_decision": dict(d)},
                    "lx": {"should_run": False, "scheduler_decision": dict(d)},
                },
                should_run_global=False,
                reason_global="already_scanned",
            ),
        )

    monkeypatch.setattr(multi_account_tick, "build_tick_scheduler_context", _sched_delivery_only)

    orig_read_scope = tnf._daily_brief_delivery_read_scope
    read_scope_calls: list[str] = []

    def _read_scope_fail_sy(req, account, market, market_date_arg):
        read_scope_calls.append(str(account))
        if str(account) == "sy":
            raise RuntimeError("sy delivery read scope exploded")
        return orig_read_scope(req, account, market, market_date_arg)

    monkeypatch.setattr(tnf, "_daily_brief_delivery_read_scope", _read_scope_fail_sy)

    orig_build_ctx = tick_run_context.build_tick_idempotency_context
    t0 = datetime(2026, 7, 21, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        multi_account_tick,
        "build_tick_idempotency_context",
        lambda *a, **kw: orig_build_ctx(*a, now_utc=t0, **kw),
    )

    def _run_via_cli(command, cwd=None, env=None, timeout=None, check=False):
        saved_env = dict(os.environ)
        try:
            if env:
                os.environ.update({k: str(v) for k, v in env.items()})
            rc = cli_main.main(list(command[1:]))
            return SimpleNamespace(returncode=int(rc), stdout="", stderr="")
        finally:
            os.environ.clear()
            os.environ.update(saved_env)

    for round_idx, accts in enumerate([["sy", "lx"], ["lx", "sy"]]):
        res = tick_cron.run_tick_cron(
            market="us",
            accounts=accts,
            config_path=str(cfg_path),
            lock_path=str(tmp_path / "tick_r11_p1_1.lock"),
            runtime_root=rt,
            cwd=tmp_path,
            run_cmd=_run_via_cli,
            preflight_config_fn=None,
            environ={},
            return_result=True,
        )
        assert res["rc"] == 2, f"round {round_idx}"
        receipt = json.loads(
            (rt / "output_runs" / res["wrapper_run_id"] / "state" / "child_tick_completion.json").read_text()
        )
        by_acct = {row["account"]: row for row in receipt["account_outcomes"]}
        assert by_acct["sy"]["notify_failed"] is True
        assert by_acct["lx"]["notify_failed"] is True
        listed, _, _ = incidents.list_incidents(repo_root=tmp_path, runtime_root=rt, config_key="us")
        rows = listed["incidents"]
        assert any(r["account"] == "sy" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)
        assert any(r["account"] == "lx" and r["error_code"] == "TICK_EXEC_FAILED" for r in rows)

    # Mutating _daily_brief_delivery_read_scope must NEVER have been invoked for lx.
    assert read_scope_calls == ["sy"]
    # Disk recovery delivery file bytes & SHA-256 MUST be byte-for-byte identical, status still 'pending'.
    after_bytes = delivery_path.read_bytes()
    assert after_bytes == before_bytes
    assert hashlib.sha256(after_bytes).hexdigest() == before_sha256
    after_state = json.loads(after_bytes.decode("utf-8"))
    assert after_state["days"][market_date]["recovery_reports"][fixed_target]["status"] == "pending"
