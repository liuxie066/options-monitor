from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import sys
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from src.infrastructure.fetch_control import check_fetch_control
from domain.domain.multi_tick import (
    DEFAULT_NOTIFICATION_PROVIDER,
)
from domain.storage.repositories import state_repo
from domain.storage.json_io import atomic_write_private_json as atomic_write_json
from src.application.notification_delivery_adapter import (
    normalize_notification_delivery_result,
    select_notification_delivery_adapter,
)
from src.application.notification_delivery_route import (
    notifications_enabled, resolve_notification_delivery_route, resolve_notification_delivery_routes,
    notification_reminder_route_key,
)
from src.application.notification_fanout_delivery import send_notification_fanout, uses_proactive_fanout
from src.application.notification_shells import render_system_notice
from src.application.account_config import accounts_from_config

_MAX_INCIDENTS = 512
_SILENCE_SECONDS = 600


class SystemAlertPreSendFailure(RuntimeError):
    """The initial incident read failed before any journal or provider attempt."""

    stage = "state_read"
    provider_attempted = False


@contextmanager
def _state_lock(path: Path):
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("system alert lock is not a regular file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_state(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("system alert state is invalid")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            state = json.load(stream)
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(state, dict):
        raise ValueError("system alert state must be an object")
    return state


def _prune_state(state: dict) -> dict:
    if len(state) <= _MAX_INCIDENTS:
        return state
    return dict(sorted(
        state.items(),
        key=lambda item: str(item[1].get("last_attempt_at") or item[1].get("recovered_at") or item[1].get("reserved_at") or "")
        if isinstance(item[1], dict) else "",
    )[-_MAX_INCIDENTS:])


def _fingerprint(unit: str, market: str, account: str, failure_code: str, stage: str) -> str:
    fields = [unit, market, account.lower(), failure_code, stage]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _send(
    base: Path, config: dict | None, message: str, key: str, *, account: str = "",
    routes: list[dict] | None = None,
    deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
) -> dict:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    if not notifications_enabled(config) and not uses_proactive_fanout(config):
        return {"delivery_confirmed": False, "provider": None, "fallback_used": False,
                "attempted": False, "reason": "notifications_disabled"}
    if uses_proactive_fanout(config):
        if routes is None and account == "all" and (config or {}).get("notifications", {}).get("routes"):
            # Project global operational notices onto configured account routes;
            # "all" is never a wildcard for account-specific business messages.
            labels = accounts_from_config(config, fallback=())
            if not labels and notifications_enabled(config):
                return {"delivery_confirmed": False, "provider": None, "fallback_used": False,
                        "attempted": False, "reason": "system_alert_scope_unavailable"}
            routes = []
            identities = set()
            for label in labels:
                for selected in resolve_notification_delivery_routes(config=config, account=label, base=base):
                    if selected["identity_key"] not in identities:
                        identities.add(selected["identity_key"])
                        routes.append(selected)
        delivery = send_notification_fanout(base=base, config=config, account=account, routes=routes,
            logical_key="system-alert:" + key, message=message,
            adapter_selector=select_notification_delivery_adapter, **controls)
        delivery["fanout_status"] = delivery.pop("status")
        if not delivery.get("attempted") and delivery.get("has_retryable_children"):
            delivery["reason"] = "notifications_disabled"
        return delivery
    try:
        route = resolve_notification_delivery_route(config=config or {})
    except Exception:
        notifications = (config or {}).get("notifications") if isinstance(config, dict) else None
        provider = notifications.get("provider") if isinstance(notifications, dict) else None
        route = {"provider": provider or DEFAULT_NOTIFICATION_PROVIDER, "target": None}
    primary_provider = str(route.get("provider") or "")
    if route.get("enabled") is False:
        return {"delivery_confirmed": False, "provider": primary_provider, "fallback_used": False,
                "attempted": False, "reason": "notifications_disabled"}

    def attempt(selected: dict, delivery_key: str, *, fallback_used: bool) -> dict:
        check_fetch_control(deadline, cancelled)
        adapter = select_notification_delivery_adapter(selected.get("provider"))
        result = adapter.send_fn(
            base=base, channel=str(selected.get("channel") or ""), target=str(selected["target"]),
            message=message, notifications=selected.get("notifications") or {},
            idempotency_key="om-" + delivery_key[:32],
            **controls,
        )
        normalized = normalize_notification_delivery_result(result, normalize_fn=adapter.normalize_fn)
        return {"delivery_confirmed": normalized.get("delivery_confirmed") is True,
                "provider": selected["provider"], "fallback_used": fallback_used,
                "attempted": True, "explicit_pre_acceptance_failure":
                    normalized.get("explicit_pre_acceptance_failure") is True}

    if str(route.get("target") or "").strip():
        try:
            identity = notification_reminder_route_key(config=config or {}, base=base)
            if routes is not None and not any(item.get("identity_key") == identity for item in routes):
                return {"delivery_confirmed": False, "provider": primary_provider, "fallback_used": False,
                        "attempted": False, "reason": "recovery_recipient_unproven"}
            result = attempt(route, key, fallback_used=False)
            if result["delivery_confirmed"] and identity:
                result["confirmed_recipients"] = [{"route_id": "legacy", "identity_key": identity}]
            return result
        except ValueError as exc:
            missing = str(exc).startswith(("Feishu bot env missing required fields:",
                                           "Feishu bot user open_id is required",
                                           "WeChat ClawBot bot_token is missing",
                                           "WeChat ClawBot binding not found:",
                                           "WeChat ClawBot binding is incomplete:"))
            return {"delivery_confirmed": False, "provider": primary_provider,
                    "fallback_used": False, "attempted": not missing}
        except Exception:
            return {"delivery_confirmed": False, "provider": primary_provider,
                    "fallback_used": False, "attempted": True}
    return {"delivery_confirmed": False, "provider": primary_provider,
            "fallback_used": False, "attempted": False}


def _audit_delivery(base: Path, *, run_id: str, incident: dict, recovery: bool = False) -> None:
    event = state_repo.normalize_audit_event({
        "event_type": "system_alert", "action": "recovery_delivery" if recovery else "failure_delivery",
        "status": "skipped" if incident.get("reason") == "notifications_disabled" else "ok" if incident.get("delivery_confirmed") else "error", "run_id": run_id,
        "account": incident.get("account"), "error_code": incident.get("failure_code"),
        "fallback_used": incident.get("fallback_used", False),
        "extra": {"provider": incident.get("provider"),
                  "delivery_confirmed": incident.get("delivery_confirmed", False),
                  "stage": incident.get("stage")},
    })
    try:
        state_repo.append_shared_audit_jsonl(base, "audit_events.jsonl", event)
        runs_root = (base / "output_runs").resolve()
        run_dir = (runs_root / run_id).resolve()
        if run_id and run_dir.is_relative_to(runs_root) and run_dir.is_dir():
            state_repo.append_run_audit_jsonl(base, run_id, "audit_events.jsonl", event)
    except Exception as exc:
        print(f"<3>SYSTEM_ALERT_AUDIT_FAILED {type(exc).__name__}", file=sys.stderr)


def system_alert_delivery_status(base: Path, *, state_path: Path | None = None) -> dict:
    """Read the active alert delivery state without contacting either provider."""
    try:
        state = _read_state(state_path or base / "output_shared" / "state" / "system_alerts.json")
    except (OSError, ValueError):
        return {"status": "degraded", "reason_code": "SYSTEM_ALERT_STATE_UNREADABLE",
                "active_count": 0, "fallback_used": False, "provider": None}
    active = [value for value in state.values() if isinstance(value, dict) and value.get("status") == "failed"]
    latest = max(active, key=lambda item: str(item.get("last_attempt_at") or ""), default={})
    enabled = [item for item in active if item.get("delivery") != "disabled"]
    unconfirmed = any(item.get("delivery_confirmed") is not True for item in enabled)
    return {"status": "degraded" if unconfirmed else "confirmed" if enabled else "disabled" if active else "unknown",
            "reason_code": "SYSTEM_ALERT_DELIVERY_UNCONFIRMED" if unconfirmed else None,
            "active_count": len(active), "fallback_used": bool(latest.get("fallback_used")),
            "provider": latest.get("provider")}


def report_system_failure(
    *,
    base: Path,
    config: dict,
    unit: str,
    market: str,
    account: str,
    failure_code: str,
    stage: str,
    run_id: str,
    rc: int,
    first_error_at: str,
    opend_login_state: str,
    silence_seconds: int = _SILENCE_SECONDS,
    message: str | None = None,
    incident_id: str | None = None,
    reservation_guard: Callable | None = None,
) -> str:
    """Reserve an incident before delivery; an uncertain send is never retried inside the silence window."""
    key = _fingerprint(unit, market, account, failure_code, stage)
    path = base / "output_shared" / "state" / "system_alerts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with (reservation_guard() if reservation_guard is not None else nullcontext()), _state_lock(path):
        try:
            state = _read_state(path)
        except (OSError, ValueError) as exc:
            raise SystemAlertPreSendFailure("system alert initial state read failed") from exc
        now = datetime.now(timezone.utc)
        previous = state.get(key)
        active = isinstance(previous, dict) and (previous.get("status") == "failed" or (
            incident_id is not None and previous.get("reserved_at") == incident_id
            and previous.get("recovery_delivery") == "unknown"))
        reopened = active and previous.get("status") == "recovered"
        if reopened:
            # Silence suppresses transport, never a new observation of failure.
            # Record a single state-transition timestamp for the reopen so incremental
            # incident feeds observe recovery -> active without advancing on pure retries.
            previous["status"] = "failed"
            previous["recovery_delivery"] = "cancelled"
            previous["state_changed_at"] = now.isoformat()
            previous.pop("recovery_last_attempt_at", None)
            previous.pop("recovered_at", None)
            for field in ("delivery", "delivery_confirmed", "provider", "fallback_used"):
                if "failure_" + field in previous:
                    previous[field] = previous["failure_" + field]
            atomic_write_json(path, state)
        if active and previous.get("failure_recipients_frozen") is True:
            # A frozen recovery plan must never acquire new failure recipients.
            return "suppressed"
        if active and notifications_enabled(config) and previous.get("delivery") != "disabled":
            try:
                prior = datetime.fromisoformat(str(previous.get("last_attempt_at") or previous["reserved_at"]))
                if (now - prior).total_seconds() < max(1, silence_seconds):
                    return "suppressed"
            except (KeyError, TypeError, ValueError):
                pass
        incident_at = str(previous.get("reserved_at") or now.isoformat()) if active else (incident_id or now.isoformat())
        confirmed_recipients = previous.get("confirmed_recipients", []) if active else []
        state_changed_at = previous.get("state_changed_at") if active else None
        state[key] = {
            "status": "failed", "reserved_at": incident_at, "last_attempt_at": now.isoformat(), "delivery": "unknown",
            "delivery_confirmed": False, "fallback_used": False, "provider": None,
            "unit": unit, "market": market, "account": account, "failure_code": failure_code,
            "stage": stage, "run_id": run_id, "rc": rc,
            "first_error_at": previous.get("first_error_at", first_error_at) if active else first_error_at,
            "opend_login_state": opend_login_state,
            "confirmed_recipients": confirmed_recipients,
            **({"state_changed_at": state_changed_at} if state_changed_at else {}),
        }
        atomic_write_json(path, _prune_state(state))
    message = message or render_system_notice(
        component="扫描服务" if "tick" in unit else "运行服务",
        status="❌ 不可用",
        fields=(("市场", market), ("账户", account), ("时间", first_error_at),
                ("影响", "本轮扫描失败，暂无最新结果" if "tick" in unit else "运行服务异常，相关功能暂不可用"),
                ("处理", {
                    "OPEND_NEEDS_PHONE_VERIFY": "请在 OpenD 完成手机验证后恢复数据连接",
                    "OPEND_NEEDS_PIC_VERIFY": "请在 OpenD 完成图片验证后恢复数据连接",
                    "OPEND_LOGIN_INVALID": "OpenD 登录已失效，请重新登录",
                    "TRADE_INTAKE_HEARTBEAT_STALE": "成交监听长时间未更新，请检查监听服务",
                    "TRADE_INTAKE_PROCESS_DOWN": "成交监听已停止，请检查监听服务",
                }.get(failure_code, "请查询运行状态，确认故障原因"))),
    )
    try:
        delivery = _send(base, config, message, hashlib.sha256((key + incident_at).encode()).hexdigest(), **({"account": account} if uses_proactive_fanout(config) else {}))
    except Exception:
        delivery = {"delivery_confirmed": False, "provider": None, "fallback_used": False, "attempted": False}
    with _state_lock(path):
        state = _read_state(path)
        if isinstance(state.get(key), dict) and state[key].get("reserved_at") == incident_at and state[key].get("last_attempt_at") == now.isoformat():
            state[key].update(delivery)
            recipients = [*confirmed_recipients, *delivery.get("confirmed_recipients", [])]
            recipients.extend({"route_id": child["route_id"], "identity_key": child["identity_key"]}
                              for child in delivery.get("children", []) if child.get("delivery_confirmed") is True)
            state[key]["confirmed_recipients"] = list({(item["route_id"], item["identity_key"]): item
                                                      for item in recipients}.values())
            state[key]["delivery"] = "disabled" if delivery.get("reason") == "notifications_disabled" else "confirmed" if delivery["delivery_confirmed"] else "unconfirmed" if delivery["attempted"] else "journal"
            atomic_write_json(path, state)
    _audit_delivery(base, run_id=run_id, incident={**state.get(key, {}), **delivery})
    if delivery.get("reason") == "notifications_disabled":
        return "suppressed"
    if not delivery["delivery_confirmed"]:
        print(f"<3>SYSTEM_ALERT_UNCONFIRMED {failure_code} provider={delivery['provider'] or '-'}", file=sys.stderr)
    return "confirmed" if delivery["delivery_confirmed"] else "unconfirmed" if delivery["attempted"] else "unconfigured"


def report_system_recovery(
    *, base: Path, config: dict, unit: str, market: str, account: str,
    failure_code: str, stage: str, message: str | None = None,
    notify: bool = True, allow_without_incident: bool = False,
    delivery_routes: list[dict] | None = None,
    reservation_guard: Callable | None = None,
    freeze_failure_recipients: bool = False,
) -> str:
    disabled = not notifications_enabled(config)
    notify = notify and not disabled
    key = _fingerprint(unit, market, account, failure_code, stage)
    path = base / "output_shared" / "state" / "system_alerts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with (reservation_guard() if reservation_guard is not None else nullcontext()), _state_lock(path):
        state = _read_state(path)
        previous = state.get(key)
        if previous is None and allow_without_incident:
            previous = {"status": "failed", "reserved_at": datetime.now(timezone.utc).isoformat()}
        if not isinstance(previous, dict):
            return "no_incident"
        retry = previous.get("status") == "recovered" and (previous.get("recovery_delivery") == "unknown" or (previous.get("recovery_delivery") == "disabled" and uses_proactive_fanout(config))) and (notify or disabled)
        if previous.get("status") != "failed" and not retry:
            return "no_incident"
        now = datetime.now(timezone.utc)
        if retry and notify and previous.get("recovery_delivery") != "disabled":
            try:
                last_attempt = datetime.fromisoformat(str(previous["recovery_last_attempt_at"]))
                if (now - last_attempt).total_seconds() < _SILENCE_SECONDS:
                    return "suppressed"
            except (KeyError, TypeError, ValueError):
                pass
        incident_at = str(previous.get("reserved_at") or "")
        attempt_at = now.isoformat()
        state[key] = {**previous, "status": "recovered",
                      "recovered_at": previous.get("recovered_at") or attempt_at,
                      "recovery_last_attempt_at": attempt_at,
                      "recovery_delivery": "unknown" if notify else "disabled",
                      "recovery_delivery_confirmed": False}
        if freeze_failure_recipients:
            state[key]["failure_recipients_frozen"] = True
        atomic_write_json(path, _prune_state(state))
    if not notify:
        if disabled:
            retire_system_failure(base=base, unit=unit, market=market, account=account,
                                  failure_code="SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED", stage="recovery_delivery")
        return "suppressed"
    message = message or render_system_notice(component="扫描服务" if "tick" in unit else "运行服务", status="✅ 已恢复", fields=(("市场", market), ("账户", account)))
    try:
        recovery_key = hashlib.sha256((key + incident_at + "-recovery").encode()).hexdigest()
        delivery = _send(base, config, message, recovery_key,
                         **({"account": account} if uses_proactive_fanout(config) else {}),
                         **({"routes": delivery_routes} if delivery_routes is not None else {}))
    except Exception:
        delivery = {"delivery_confirmed": False, "provider": None, "fallback_used": False, "attempted": False}
    confirmed = delivery["delivery_confirmed"]
    with _state_lock(path):
        state = _read_state(path)
        if (isinstance(state.get(key), dict) and state[key].get("reserved_at") == incident_at
                and state[key].get("recovery_last_attempt_at") == attempt_at):
            for field in ("delivery_confirmed", "fallback_used", "provider"):
                state[key].setdefault("failure_" + field, state[key].get(field))
                state[key][field] = delivery[field]
            state[key].setdefault("failure_delivery", state[key].get("delivery"))
            state[key]["delivery"] = "disabled" if delivery.get("reason") == "notifications_disabled" else "confirmed" if confirmed else "unconfirmed" if delivery["attempted"] else "journal"
            state[key]["recovery_delivery"] = "disabled" if delivery.get("reason") == "notifications_disabled" else "confirmed" if confirmed else "unknown"
            state[key]["recovery_delivery_confirmed"] = confirmed
            state[key]["recovery_fallback_used"] = delivery["fallback_used"]
            state[key]["recovery_provider"] = delivery["provider"]
            for field in ("fanout_id", "children", "has_retryable_children", "fanout_status"):
                if field in delivery:
                    state[key]["recovery_" + field] = delivery[field]
            atomic_write_json(path, state)
    _audit_delivery(base, run_id=str(previous.get("run_id") or ""),
                    incident={**previous, **delivery}, recovery=True)
    if delivery.get("reason") == "notifications_disabled":
        retire_system_failure(base=base, unit=unit, market=market, account=account,
                              failure_code="SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED", stage="recovery_delivery")
        return "suppressed"
    try:
        report_system_meta_signal(
            base=base, unit=unit, market=market, account=account,
            failure_code="SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED", stage="recovery_delivery",
            run_id=str(previous.get("run_id") or ""), degraded=not confirmed,
            reason=f"{failure_code}:{stage}", external=False,
        )
    except Exception as exc:
        print(f"<3>SYSTEM_RECOVERY_META_FAILED {type(exc).__name__}", file=sys.stderr)
    return "confirmed" if confirmed else "unconfirmed"


def retire_system_failure(
    *, base: Path, unit: str, market: str, account: str, failure_code: str, stage: str,
) -> None:
    """Silently close a removed alert rule without asserting recovery."""
    key = _fingerprint(unit, market, account, failure_code, stage)
    path = base / "output_shared" / "state" / "system_alerts.json"
    with _state_lock(path):
        state = _read_state(path)
        if isinstance(state.get(key), dict) and state[key].get("status") == "failed":
            state[key]["status"] = "retired"
            state[key]["retired_at"] = datetime.now(timezone.utc).isoformat()
            atomic_write_json(path, state)


def report_system_meta_signal(
    *, base: Path, unit: str, market: str, account: str, failure_code: str,
    stage: str, run_id: str, degraded: bool, reason: str = "",
    config: dict | None = None, external: bool = False,
    deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
) -> str:
    """Record a meta incident and attempt one external delivery per incident when configured."""
    key = _fingerprint(unit, market, account, failure_code, stage)
    path = base / "output_shared" / "state" / "system_alerts.json"
    now = datetime.now(timezone.utc).isoformat()
    with _state_lock(path):
        state = _read_state(path)
        previous = state.get(key)
        active = isinstance(previous, dict) and previous.get("status") == "failed"
        if degraded == active:
            return "suppressed" if degraded else "no_incident"
        if degraded:
            state[key] = {
                "status": "failed", "reserved_at": now, "last_attempt_at": now,
                "delivery": "journal", "unit": unit, "market": market,
                "account": account, "failure_code": failure_code, "stage": stage,
                "run_id": run_id, "reason": reason, "fallback_used": False,
                "provider": None, "delivery_confirmed": False,
            }
        else:
            state[key]["status"] = "recovered"
            state[key]["recovered_at"] = now
        atomic_write_json(path, _prune_state(state))
    event = "SYSTEM_META_ALERT" if degraded else "SYSTEM_META_RECOVERY"
    priority = "<3>" if degraded else "<4>"
    print(priority + event + " " + json.dumps({
        "unit": unit, "market": market, "account": account,
        "failure_code": failure_code, "stage": stage, "run_id": run_id,
        "reason": reason,
    }, ensure_ascii=False, separators=(",", ":")), file=sys.stderr)
    if external:
        notice = render_system_notice(component="系统告警", status="❌ 不可用" if degraded else "✅ 已恢复",
                                      fields=(("市场", market), ("账户", account),
                                              ("影响", "故障记录或通知异常，请查询运行状态" if degraded else "故障记录或通知已恢复")))
        try:
            controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
            delivery = _send(
                base, config, notice,
                hashlib.sha256((key + str(state[key].get("reserved_at") or now) + ("-recovery" if not degraded else "")).encode()).hexdigest(),
                **({"account": account} if uses_proactive_fanout(config) else {}), **controls,
            )
        except Exception:
            delivery = {"delivery_confirmed": False, "provider": None, "fallback_used": False, "attempted": False}
        with _state_lock(path):
            current = _read_state(path)
            if isinstance(current.get(key), dict) and current[key].get("reserved_at") == state[key].get("reserved_at"):
                current[key].update(delivery)
                current[key]["delivery"] = "disabled" if delivery.get("reason") == "notifications_disabled" else "confirmed" if delivery["delivery_confirmed"] else "unconfirmed" if delivery["attempted"] else "journal"
                atomic_write_json(path, current)
        _audit_delivery(base, run_id=run_id, incident={"account": account, "failure_code": failure_code,
                                                    "stage": stage, **delivery}, recovery=not degraded)
    return "signaled" if degraded else "recovered"
