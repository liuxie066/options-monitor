from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.application import system_alerts
from src.application.trades import listener_watchdog as watchdog
from src.application.trades.listener_status import classify_listener

START = datetime(2026, 12, 5, 0, 58, tzinfo=timezone.utc)
UNIT = "options-monitor-trade-intake.service"
ROUTE = {"route_id": "legacy", "identity_key": "fixture-identity"}


def snapshot(seconds=0, connection="ready", count=0, generation=None):
    return {"source_id": "sy", "account": "sy", "status": "listening" if connection == "ready" else connection,
            "started_at_utc": (generation or START - timedelta(minutes=10)).isoformat(),
            "listener_connection_state": connection, "listener_connection_changed_at_utc": max(START, generation or START).isoformat(),
            "last_heartbeat_utc": (START + timedelta(seconds=seconds)).isoformat(), "restart_count": count}


@pytest.fixture
def rig(monkeypatch, tmp_path):
    sends = []
    current = [START]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current[0]
    monkeypatch.setattr(system_alerts, "datetime", Clock)
    def send(base, config, message, key, **kwargs):
        sends.append({"message": message, "key": key, **kwargs})
        return {"delivery_confirmed": True, "provider": "fixture", "fallback_used": False,
                "attempted": True, "confirmed_recipients": [ROUTE]}
    monkeypatch.setattr(system_alerts, "_send", send)
    monkeypatch.setattr(watchdog, "resolve_notification_delivery_routes", lambda **_: [ROUTE])
    config = {"notifications": {"enabled": True}}
    def check(seconds, state=None, active=True, account="sy", service_started=None):
        current[0] = START + timedelta(seconds=seconds)
        return watchdog.check_source(base=tmp_path, config=config, unit=UNIT, market="us",
            source={"id": account, "account": account}, status=state if state is not None else snapshot(seconds),
            active=active, now=current[0], service_started_at=service_started)
    return check, sends, tmp_path, current


@pytest.mark.parametrize("state,active,expected", [
    ({}, False, "stopped"), ({}, None, "unknown"), ({}, True, "unknown"),
    ({"status": "failed", "last_heartbeat_utc": START.isoformat()}, True, "unknown"),
    ({"status": "once", "last_heartbeat_utc": START.isoformat()}, True, "unknown"),
    (snapshot(connection="reconnecting"), True, "reconnecting"),
    (snapshot(connection="blocked"), True, "blocked"),
    (snapshot(), True, "ready"),
])
def test_classification(state, active, expected):
    assert classify_listener(state, active=active, now=START) == expected


@pytest.mark.parametrize("age,expected", [(1200, "ready"), (1201, "stale"), (-60, "ready"), (-61, "unknown")])
def test_heartbeat_boundaries(age, expected):
    state = snapshot()
    state["last_heartbeat_utc"] = (START - timedelta(seconds=age)).isoformat()
    assert classify_listener(state, active=True, now=START) == expected


def test_five_second_reconnect_is_silent(rig):
    check, sends, _, _ = rig
    check(0, snapshot(connection="reconnecting"))
    check(5)
    check(65)
    check(125)
    assert sends == []


def test_persistent_reconnect_and_correlated_stable_recovery(rig):
    check, sends, _, _ = rig
    check(0, snapshot(connection="reconnecting"))
    check(59, snapshot(59, "reconnecting"))
    assert not sends
    check(60, snapshot(60, "reconnecting"))
    assert len(sends) == 1
    assert "连接未恢复" in sends[0]["message"]
    assert "市场｜us" not in sends[0]["message"]
    check(61)
    check(180)
    assert len(sends) == 1
    check(181)
    assert len(sends) == 2
    assert "已恢复" in sends[1]["message"]
    assert sends[1]["routes"] == [ROUTE]
    check(300)
    assert len(sends) == 2


def test_same_snapshot_cannot_prove_recovery(rig):
    check, sends, _, _ = rig
    check(0, active=False)
    state = snapshot(1)
    check(1, state)
    check(121, state)
    assert len(sends) == 1
    check(122)
    assert len(sends) == 2


def test_restarts_and_flaps_never_restart_outage_clock(rig):
    check, sends, _, _ = rig
    check(0, snapshot(connection="reconnecting"))
    check(30, snapshot(30, "starting", generation=START + timedelta(seconds=1)))
    check(60, snapshot(60, "reconnecting", generation=START + timedelta(seconds=1)))
    assert len(sends) == 1
    assert "2026-12-05 08:58:00" in sends[0]["message"]
    check(61, snapshot(61, generation=START + timedelta(seconds=1)))
    check(180, snapshot(180, count=1, generation=START + timedelta(seconds=1)))
    check(181, snapshot(181, count=1, generation=START + timedelta(seconds=1)))
    check(300, snapshot(300, count=1, generation=START + timedelta(seconds=1)))
    assert len(sends) == 1
    check(301, snapshot(301, count=1, generation=START + timedelta(seconds=1)))
    assert len(sends) == 2


def test_count_increase_while_ready_reports_instability(rig):
    check, sends, _, _ = rig
    check(0)
    check(1, snapshot(1, count=1))
    check(30, snapshot(30, count=1))
    check(61, snapshot(61, count=2))
    assert len(sends) == 1
    assert "连接不稳定" in sends[0]["message"]


def test_unknown_delivery_never_creates_orphan_recovery(rig, monkeypatch):
    check, sends, _, _ = rig
    def unknown(*args, **kwargs):
        sends.append(kwargs)
        return {"delivery_confirmed": False, "provider": "fixture", "fallback_used": False, "attempted": True}
    monkeypatch.setattr(system_alerts, "_send", unknown)
    check(0, active=False)
    check(1)
    check(121)
    assert len(sends) == 1


def test_legacy_multiple_incidents_recover_once_without_renewed_grace(rig):
    check, sends, base, _ = rig
    path = base / "output_shared/state/system_alerts.json"
    path.parent.mkdir(parents=True)
    incidents = {}
    for market, code, stage in [("us", "TRADE_INTAKE_HEARTBEAT_STALE", "heartbeat"),
                                ("hk", "SERVICE_TERMINAL_FAILURE", "unit_failed")]:
        item = {"unit": UNIT, "market": market, "account": "sy", "failure_code": code, "stage": stage,
                "status": "failed", "reserved_at": START.isoformat(), "first_error_at": START.isoformat(),
                "last_attempt_at": START.isoformat(), "confirmed_recipients": [ROUTE]}
        incidents[system_alerts._fingerprint(UNIT, market, "sy", code, stage)] = item
    path.write_text(json.dumps(incidents))
    check(0, snapshot(connection="reconnecting"))
    assert not sends  # Existing reservation, no duplicate first alert.
    check(1)
    check(121)
    assert len(sends) == 1
    assert "已恢复" in sends[0]["message"]
    assert all(item["status"] == "recovered" for item in json.loads(path.read_text()).values())


def test_corrupt_observation_state_is_preserved(rig):
    check, sends, base, _ = rig
    path = base / "output_shared/state/trade_intake_watchdog.json"
    path.parent.mkdir(parents=True)
    path.write_text('{broken')
    with pytest.raises(ValueError):
        check(0)
    assert path.read_text() == '{broken'
    assert not sends


def test_startup_budget_is_not_renewed_by_heartbeat(rig):
    check, sends, _, _ = rig
    check(0, snapshot(connection="starting"))
    check(1200, snapshot(1200, "starting"))
    assert not sends
    check(1201, snapshot(1201, "starting"))
    assert len(sends) == 1


def test_old_generation_is_not_a_recovery(rig):
    check, sends, _, _ = rig
    check(0, service_started=START)
    assert len(sends) == 1
    assert "无法确认" in sends[0]["message"]


def test_lifecycle_evidence_survives_maintenance_writes(tmp_path):
    from src.application.trades.auto_intake import _write_listener_status
    state = {}
    path = tmp_path / "status.json"
    _write_listener_status(path, state, status="reconnecting", stage="listener_exception",
                           listener_connection_state="reconnecting", restart_count=3)
    changed = state["listener_connection_changed_at_utc"]
    _write_listener_status(path, state, status="reconnecting", stage="receipt_recovery")
    data = json.loads(path.read_text())
    assert data["restart_count"] == 3
    assert data["listener_connection_state"] == "reconnecting"
    assert data["listener_connection_changed_at_utc"] == changed


def test_new_stop_invalidates_a_recovery_before_reservation(rig, monkeypatch):
    check, sends, _, _ = rig
    check(0, active=False)
    check(1)
    original = watchdog._confirmed_routes
    def routes(*args):
        check(122, active=False)
        return original(*args)
    monkeypatch.setattr(watchdog, "_confirmed_routes", routes)
    check(121)
    assert len(sends) == 1
    assert "已恢复" not in sends[0]["message"]


def test_unconfirmed_recovery_retries_only_after_stable_again(rig, monkeypatch):
    check, sends, base, _ = rig
    original = system_alerts._send
    def unconfirmed(base, config, message, key, **kwargs):
        result = original(base, config, message, key, **kwargs)
        if "已恢复" in message:
            result.update(delivery_confirmed=False, attempted=True, confirmed_recipients=[])
        return result
    monkeypatch.setattr(system_alerts, "_send", unconfirmed)
    check(0, active=False)
    check(1)
    assert check(121) == "unconfirmed"
    check(122)
    assert len(sends) == 2
    check(123, active=False)
    incidents = json.loads((base / "output_shared/state/system_alerts.json").read_text())
    incident = next(item for item in incidents.values() if item.get("failure_code") == watchdog.FAILURE_CODE)
    assert incident["status"] == "failed"
    assert incident["recovery_delivery"] == "cancelled"
    assert "recovery_last_attempt_at" not in incident
    assert len(sends) == 2  # The silence window suppresses transport, not failure state.
    check(721, active=False)
    assert all("已恢复" not in item["message"] for item in sends[2:])
    check(722)
    check(842)
    assert "已恢复" in sends[-1]["message"]
    assert sends[-1]["key"] == sends[1]["key"]


def test_partial_fanout_limits_recovery_to_confirmed_current_routes(monkeypatch, tmp_path):
    yes = {"route_id": "yes", "identity_key": "a", "delivery_confirmed": True}
    no = {"route_id": "no", "identity_key": "b", "delivery_confirmed": False}
    monkeypatch.setattr(watchdog, "read_notification_fanout", lambda **_: {"children": [yes, no]})
    monkeypatch.setattr(watchdog, "resolve_notification_delivery_routes", lambda **_: [yes, no,
        {"route_id": "added", "identity_key": "c"}])
    assert watchdog._confirmed_routes(tmp_path, {}, "sy", [{"fanout_id": "old"}]) == [yes]


def test_bad_fields_and_counter_reset_are_not_healthy(rig):
    check, sends, _, _ = rig
    check(0, snapshot(count=2))
    check(1, snapshot(1, count=0))
    assert "无法确认" in sends[0]["message"]
    for field in ("status", "listener_connection_state"):
        state = snapshot()
        state[field] = []
        assert classify_listener(state, active=True, now=START) == "unknown"


def test_future_process_timestamp_cannot_prove_ready():
    state = snapshot()
    state["started_at_utc"] = (START + timedelta(seconds=61)).isoformat()
    assert classify_listener(state, active=True, now=START) == "unknown"


def test_frozen_recovery_prevents_late_orphan_failure_with_real_fanout(rig, monkeypatch):
    from src.application import notification_delivery_route
    from src.application.notification_fanout_delivery import send_notification_fanout

    check, _, base, clock = rig
    routes = [{"route_id": name, "identity_key": name, "provider": "fixture",
               "channel": "fixture", "target": name} for name in ("A", "B")]
    monkeypatch.setattr(watchdog, "resolve_notification_delivery_routes", lambda **_: routes)
    monkeypatch.setattr(notification_delivery_route, "notification_delivery_route_is_current", lambda **_: True)
    events = []

    def transport(**kwargs):
        seconds = int((clock[0] - START).total_seconds())
        recovery = "已恢复" in kwargs["message"]
        target = kwargs["target"]
        confirmed = seconds >= 842 if recovery else target == "A" or seconds >= 721
        events.append((seconds, target, "recovery" if recovery else "failure", confirmed))
        return {"delivery_confirmed": confirmed, "explicit_pre_acceptance_failure": not confirmed,
                "attribution_route_key": target}

    def send(base, config, message, key, **kwargs):
        result = send_notification_fanout(
            base=base, config=config, account="sy", logical_key="system-alert:" + key, message=message,
            routes=kwargs.get("routes", routes), send_fn=transport, normalize_fn=lambda **_: {},
            now_ms=int(clock[0].timestamp() * 1000))
        result["fanout_status"] = result.pop("status")
        return result

    monkeypatch.setattr(system_alerts, "_send", send)
    check(0, active=False)  # A received the failure; B has a retryable explicit failure.
    check(1)
    assert check(121) == "unconfirmed"  # The recovery plan freezes A only.
    check(123, active=False)
    check(721, active=False)  # B transport would now succeed if incorrectly retried.
    check(722)
    assert check(842) == "confirmed"
    assert events == [(0, "A", "failure", True), (0, "B", "failure", False),
                      (121, "A", "recovery", False), (842, "A", "recovery", True)]
    incidents = json.loads((base / "output_shared/state/system_alerts.json").read_text())
    incident = next(item for item in incidents.values() if item.get("failure_code") == watchdog.FAILURE_CODE)
    assert incident["status"] == "recovered"
    assert incident["recovery_delivery"] == "confirmed"
    assert incident["confirmed_recipients"] == [{"route_id": "A", "identity_key": "A"}]
    # Closing this episode releases the freeze; a later outage has fresh obligations.
    check(900, active=False)
    assert events[-2:] == [(900, "A", "failure", True), (900, "B", "failure", True)]


@pytest.mark.parametrize("contents,expected_reason", [
    (None, "starting"), ("{broken", "unknown"), ("[]", "unknown"), ("{}", "unknown"),
])
def test_only_missing_listener_file_gets_initial_startup_budget(rig, monkeypatch, contents, expected_reason):
    import subprocess
    from src.application import service_failure_alert

    _, sends, base, _ = rig
    status_path = base / "listener.json"
    if contents is not None:
        status_path.write_text(contents)
    config_path = base / "config.json"
    config_path.write_text(json.dumps({"notifications": {"enabled": True}}))
    monkeypatch.setattr(service_failure_alert, "resolve_trade_intake_config", lambda _: {"sources": [
        {"id": "sy", "account": "sy", "status_path": str(status_path)}]})
    monkeypatch.setattr(service_failure_alert.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(
        args[0], 0, "ActiveState=active\nExecMainStartTimestamp=Sat 2026-12-05 00:58:00 UTC\n", ""))
    assert service_failure_alert.check_trade_intake_heartbeat(
        unit=UNIT, market="us", config_path=str(config_path), runtime_root=base, now=START) == 0
    observations = json.loads((base / "output_shared/state/trade_intake_watchdog.json").read_text())
    entry = next(iter(observations["sources"].values()))
    if expected_reason == "starting":
        assert entry["startup_since"] == START.isoformat()
        assert "first_observed_bad_at" not in entry
        assert sends == []
        assert not status_path.exists()
    else:
        assert entry["current_reason"] == "unknown"
        assert len(sends) == 1
        assert "无法确认" in sends[0]["message"]
        assert status_path.read_text() == contents
