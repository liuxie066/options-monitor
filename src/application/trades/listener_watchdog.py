"""Account-scoped listener observation and notification correlation.

This watchdog only reads listener evidence. It never probes or repairs a broker.
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
from functools import partial
from datetime import datetime
from pathlib import Path

from domain.storage.json_io import atomic_write_private_json
from src.application import system_alerts
from src.application.notification_delivery_route import resolve_notification_delivery_routes
from src.application.notification_fanout import read_notification_fanout
from src.application.notification_shells import render_system_notice
from src.application.payload_helpers import parse_utc
from src.application.trades.listener_status import classify_listener
from src.infrastructure.run_log import create_run_id

RECONNECT_SECONDS = 60
STABLE_SECONDS = 120
STARTUP_SECONDS = 1200
FAILURE_CODE = "TRADE_INTAKE_UNAVAILABLE"
LEGACY_CODES = {"TRADE_INTAKE_PROCESS_DOWN", "TRADE_INTAKE_HEARTBEAT_STALE", "SERVICE_TERMINAL_FAILURE",
                "OPEND_LOGIN_INVALID", "OPEND_NEEDS_PHONE_VERIFY", "OPEND_NEEDS_PIC_VERIFY", FAILURE_CODE}


class SupersededObservation(RuntimeError):
    """A newer observation won before this notification was reserved."""


@contextmanager
def _observation_guard(path: Path, key: str, expected: dict):
    # Same watchdog -> alert lock order as observation; released before network IO.
    with system_alerts._state_lock(path):
        if system_alerts._read_state(path).get("sources", {}).get(key) != expected:
            raise SupersededObservation("listener observation was superseded")
        yield


def _incidents(base: Path, unit: str, account: str) -> list[dict]:
    path = base / "output_shared/state/system_alerts.json"
    with system_alerts._state_lock(path):
        state = system_alerts._read_state(path)
    return [value for value in state.values() if isinstance(value, dict) and value.get("unit") == unit
            and value.get("account") == account and value.get("failure_code") in LEGACY_CODES
            and (value.get("status") == "failed" or (value.get("status") == "recovered"
                 and value.get("recovery_delivery") == "unknown"))]


def _fields(incident: dict) -> dict:
    return {field: incident[field] for field in ("unit", "market", "account", "failure_code", "stage")}


def _notice(account: str, reason: str, first: str, heartbeat: str, *, recovery: bool = False,
            auth_code: str = "") -> str:
    labels = {"stopped": "监听已停止", "blocked": "监听需要处理", "stale": "心跳超时",
              "unknown": "无法确认", "starting": "启动未完成", "reconnecting": "连接未恢复",
              "unstable": "连接不稳定"}
    explanations = {"stopped": "成交监听进程或来源已停止", "blocked": "监听被阻断或出现异常",
                    "stale": "监听状态超过20分钟未更新", "unknown": "监听状态缺失或无法确认",
                    "starting": "监听尚未完成启动", "reconnecting": "交易连接暂未就绪，正在自动重连",
                    "unstable": "观察期间重新连接，当前已连接，稳定性待确认"}
    instant = parse_utc(first)
    from datetime import timezone, timedelta
    displayed = instant.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S（北京时间）") if instant else first
    fields = [("账户", account), ("范围", "账户级成交监听"), ("首次发现", displayed)]
    if recovery:
        fields.append(("说明", "连接状态已连续观察稳定，心跳持续更新"))
    else:
        instruction = {"OPEND_NEEDS_PHONE_VERIFY": "请在 OpenD 完成手机验证",
                       "OPEND_NEEDS_PIC_VERIFY": "请在 OpenD 完成图片验证",
                       "OPEND_LOGIN_INVALID": "OpenD 登录已失效，请重新登录"}.get(auth_code)
        fields.extend([("原因", explanations[reason]), ("最后心跳", heartbeat or "未知"),
                       ("处理", instruction or "请检查监听服务与 OpenD 连接状态")])
    return render_system_notice(component="成交监听", status="✅ 监听连接已恢复" if recovery else labels[reason],
                                fields=fields)


def _confirmed_routes(base: Path, config: dict, account: str, incidents: list[dict]) -> list[dict]:
    identities = set()
    for incident in incidents:
        recipients = list(incident.get("confirmed_recipients") or [])
        # Legacy fanout snapshots already own durable per-recipient receipts.
        if incident.get("fanout_id"):
            snapshot = read_notification_fanout(base=base, fanout_id=incident["fanout_id"])
            recipients.extend(child for child in (snapshot or {}).get("children", [])
                              if child.get("delivery_confirmed") is True)
        identities.update((item.get("route_id"), item.get("identity_key")) for item in recipients)
    return [route for route in resolve_notification_delivery_routes(config=config, account=account, base=base)
            if (route["route_id"], route["identity_key"]) in identities]


def _observe(entry: dict, status: dict, *, reason: str, now: datetime, incidents: list[dict],
             service_started_at: datetime | None) -> tuple[dict, str | None, str]:
    """Advance one durable observation. Return the action without doing network IO."""
    stamp = now.isoformat()
    prior_check = parse_utc(entry.get("last_checked_at"))
    if prior_check is not None and now < prior_check:
        # Replayed samples cannot mature a grace period or prove recovery.
        entry.pop("healthy_since", None)
        reason = "unknown"
    elif prior_check == now and reason == "ready":
        return entry, None, reason
    generation = status.get("started_at_utc")
    count = status.get("restart_count")
    if reason == "ready" and count is not None and (not isinstance(count, int) or isinstance(count, bool) or count < 0):
        reason = "unknown"
    changed_generation = bool(entry.get("generation") and generation and entry["generation"] != generation)
    increased_count = (entry.get("generation") == generation and isinstance(count, int)
                       and isinstance(entry.get("restart_count"), int) and count > entry["restart_count"])
    decreased_count = (entry.get("generation") == generation and isinstance(count, int)
                       and isinstance(entry.get("restart_count"), int) and count < entry["restart_count"])
    if decreased_count and reason == "ready":
        reason = "unknown"
    if reason == "ready" and (changed_generation or increased_count):
        reason = "unstable"
    entry.update(last_checked_at=stamp, generation=generation)
    if count is not None:
        entry["restart_count"] = count
    if incidents and not entry.get("first_observed_bad_at"):
        entry["first_observed_bad_at"] = min(str(item.get("first_error_at") or item["reserved_at"])
                                              for item in incidents)
        entry["bad_samples"] = 2
    if reason == "starting" and not entry.get("first_observed_bad_at") and not incidents:
        entry.setdefault("startup_since", (service_started_at or now).isoformat())
        startup = parse_utc(entry["startup_since"])
        if startup is not None and 0 <= (now - startup).total_seconds() <= STARTUP_SECONDS:
            return entry, None, reason
        entry["first_observed_bad_at"] = entry["startup_since"]
        entry["bad_samples"] = 1
    if reason != "ready":
        entry.setdefault("first_observed_bad_at", stamp)
        entry["current_reason"] = reason
        entry["bad_samples"] = entry.get("bad_samples", 0) + 1
        entry.pop("healthy_since", None)
        entry.pop("healthy_heartbeat", None)
        first = parse_utc(entry["first_observed_bad_at"])
        elapsed = (now - first).total_seconds() if first else RECONNECT_SECONDS
        immediate = reason in {"stopped", "blocked", "unknown", "stale"}
        matured = elapsed >= RECONNECT_SECONDS and entry["bad_samples"] >= 2
        return entry, "failure" if immediate or matured or incidents else None, reason
    if not entry.get("first_observed_bad_at"):
        entry.pop("startup_since", None)
        return entry, None, reason
    if "healthy_since" not in entry:
        entry.update(healthy_since=stamp, healthy_heartbeat=status.get("last_heartbeat_utc"), healthy_samples=0)
    entry["healthy_samples"] = entry.get("healthy_samples", 0) + 1
    since = parse_utc(entry["healthy_since"])
    initial_heartbeat = parse_utc(entry.get("healthy_heartbeat"))
    heartbeat = parse_utc(status.get("last_heartbeat_utc"))
    stable = (since is not None and (now - since).total_seconds() >= STABLE_SECONDS
              and entry["healthy_samples"] >= 2 and heartbeat is not None
              and initial_heartbeat is not None and heartbeat > initial_heartbeat)
    return entry, "recovery" if stable else None, reason


def check_source(*, base: Path, config: dict, unit: str, market: str, source: dict,
                 status: dict, active: bool | None, now: datetime,
                 service_started_at: datetime | None = None, status_missing: bool = False) -> str:
    account = str(source.get("account") or "").strip().lower()
    if not account:
        raise ValueError("listener source account is missing")
    if status.get("source_id") not in (None, source.get("id"), account) or status.get("account") not in (None, account):
        status = {}
    reason = classify_listener(status, active=active, now=now, service_started_at=service_started_at)
    if (reason == "unknown" and status_missing and active is True and service_started_at is not None
            and 0 <= (now - service_started_at).total_seconds() <= STARTUP_SECONDS):
        reason = "starting"
    path = base / "output_shared/state/trade_intake_watchdog.json"
    key = hashlib.sha256((unit + ":" + account).encode()).hexdigest()
    with system_alerts._state_lock(path):
        state = system_alerts._read_state(path)
        if state and (state.get("schema_version") != 1 or not isinstance(state.get("sources"), dict)):
            raise ValueError("listener watchdog state schema is invalid")
        state = state or {"schema_version": 1, "sources": {}}
        entry = state["sources"].get(key, {})
        if not isinstance(entry, dict):
            raise ValueError("listener watchdog source state is invalid")
        incidents = _incidents(base, unit, account)
        entry, action, reason = _observe(entry, status, reason=reason, now=now, incidents=incidents,
                                         service_started_at=service_started_at)
        entry.update(unit=unit, account=account)
        state["sources"][key] = entry
        atomic_write_private_json(path, state)
    if action is None:
        return "suppressed"
    first = entry["first_observed_bad_at"]
    message = _notice(account, reason, first, str(status.get("last_heartbeat_utc") or ""), recovery=action == "recovery",
                      auth_code=str(status.get("reason_code") or status.get("error_code") or ""))
    primary = incidents[0] if incidents else {"unit": unit, "market": "account", "account": account,
                                             "failure_code": FAILURE_CODE, "stage": "heartbeat"}
    fields = _fields(primary)
    guard = partial(_observation_guard, path, key, entry)
    if action == "failure":
        try:
            return system_alerts.report_system_failure(base=base, config=config, **fields, run_id=create_run_id(),
                rc=-1 if active is False else 0, first_error_at=first, opend_login_state="unknown", message=message,
                incident_id=primary.get("reserved_at") or first, reservation_guard=guard)
        except SupersededObservation:
            return "suppressed"
    if incidents:
        routes = _confirmed_routes(base, config, account, incidents)
        try:
            result = system_alerts.report_system_recovery(base=base, config=config, **fields, message=message,
                                                          notify=bool(routes), delivery_routes=routes,
                                                          reservation_guard=guard, freeze_failure_recipients=True)
        except SupersededObservation:
            return "suppressed"
        if result not in {"confirmed", "suppressed", "no_incident"}:
            return result
        remaining = _incidents(base, unit, account)
        if any(item.get("reserved_at") == primary.get("reserved_at") and item.get("recovery_delivery") == "unknown"
               for item in remaining):
            return "suppressed"
        # Recovery aliases are retired only after the one correlated send has a result.
        for alias in incidents[1:]:
            try:
                system_alerts.report_system_recovery(base=base, config=config, **_fields(alias), notify=False,
                                                     reservation_guard=guard)
            except SupersededObservation:
                return "suppressed"
    with system_alerts._state_lock(path):
        state = system_alerts._read_state(path)
        # A concurrent OnFailure observation invalidates this stable sample.
        if state.get("sources", {}).get(key) == entry:
            state["sources"][key] = {"unit": unit, "account": account, "last_checked_at": now.isoformat(),
                                     "generation": entry.get("generation"), "restart_count": entry.get("restart_count")}
            atomic_write_private_json(path, state)
    return "confirmed" if incidents else "suppressed"
