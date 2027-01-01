from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from domain.domain.error_policy import classify_failure
from domain.domain.engine import build_opend_unhealthy_execution_plan, resolve_multi_tick_engine_entrypoint
from domain.domain.fetch_source import is_futu_fetch_source
from domain.storage.repositories import state_repo
from src.application.account_config import resolve_configured_accounts
from src.application.config_sections import (
    resolve_watchlist_config,
    set_watchlist_config,
)
from src.application.multi_tick.misc import _safe_runlog_data
from src.application.multi_tick.opend_guard import (
    clear_opend_phone_verify_pending,
    is_opend_phone_verify_pending,
    mark_opend_phone_verify_pending,
    opend_probe_scope_id,
    read_opend_phone_verify_pending_state,
    send_opend_alert,
    send_opend_recovery_notice,
)
from src.application.multi_tick.project_guard import admit_project_run, apply_project_load_shed
from src.application.multi_tick_watchdog import (
    _broker_probe_owners,
    required_opend_probes,
    run_multi_tick_watchdog,
)
from src.application.plugin_runtime import PluginUnavailableError
from src.application.provider_admission import run_market_watchdog as run_opend_watchdog
from src.application.tick_account_execution import resolve_default_account
from src.infrastructure.io_utils import parse_last_json_obj, utc_now


@dataclass(frozen=True)
class TickGuardRequest:
    base: Path
    base_cfg: dict[str, Any]
    accounts: list[str]
    default_account: str
    market_config: str
    no_send: bool
    opend_phone_verify_continue: bool
    vpy: Path
    runlog: Any
    audit_helper: Any
    complete_tick_idempotency_fn: Callable[..., None]
    allow_operational_side_effects: bool = True
    admit_project_run_fn: Callable[..., dict[str, Any]] = admit_project_run
    apply_project_load_shed_fn: Callable[..., list[str]] = apply_project_load_shed
    clear_opend_phone_verify_pending_fn: Callable[..., None] = clear_opend_phone_verify_pending
    is_opend_phone_verify_pending_fn: Callable[..., bool] = is_opend_phone_verify_pending
    run_opend_watchdog_fn: Callable[..., Any] = run_opend_watchdog
    mark_opend_phone_verify_pending_fn: Callable[..., None] = mark_opend_phone_verify_pending
    send_opend_alert_fn: Callable[..., Any] = send_opend_alert
    send_opend_recovery_notice_fn: Callable[..., Any] = send_opend_recovery_notice


@dataclass(frozen=True)
class TickGuardOutcome:
    should_continue: bool
    return_code: int
    base_cfg: dict[str, Any]
    accounts: list[str]
    default_account: str
    bj_tz: ZoneInfo
    blocked_accounts: dict[str, dict[str, Any]] = field(default_factory=dict)
    load_shed_accounts: tuple[str, ...] = ()


def run_tick_guard_flow(request: TickGuardRequest) -> TickGuardOutcome:
    base_cfg = request.base_cfg
    accounts = [str(a).strip() for a in request.accounts if str(a).strip()]
    original_accounts = list(accounts)
    default_account = request.default_account
    bj_tz = ZoneInfo("Asia/Shanghai")
    load_shed_applied = False
    shed_accounts: tuple[str, ...] = ()

    def outcome(
        should_continue: bool,
        return_code: int = 0,
        *,
        blocked_accounts: dict[str, dict[str, Any]] | None = None,
    ) -> TickGuardOutcome:
        return TickGuardOutcome(
            should_continue=should_continue,
            return_code=return_code,
            base_cfg=base_cfg,
            accounts=accounts,
            default_account=default_account,
            bj_tz=bj_tz,
            blocked_accounts=dict(blocked_accounts or {}),
            load_shed_accounts=shed_accounts,
        )

    guard_admission = request.admit_project_run_fn(request.base, base_cfg)
    if not bool(guard_admission.get("allowed")):
        msg = str(guard_admission.get("reason") or "project guard blocked")
        err = str(guard_admission.get("error_code") or "PROJECT_GUARD_BLOCKED")
        request.runlog.safe_event("project_guard", "skip", error_code=err, message=msg)
        request.runlog.safe_event("run_end", "skip", error_code=err, message=msg)
        request.complete_tick_idempotency_fn(status="skipped", message=msg)
        return outcome(False, 0)

    accounts_effective = request.apply_project_load_shed_fn(accounts, guard_admission)
    if accounts_effective != accounts:
        load_shed_applied = True
        active_account_ids = {
            str(account).strip().lower()
            for account in accounts_effective
            if str(account).strip()
        }
        shed_accounts = tuple(
            acct for acct in original_accounts if acct.strip().lower() not in active_account_ids
        )
        default_account_id = str(default_account or "").strip().lower()
        default_after_load_shed = None
        if default_account_id in active_account_ids:
            default_after_load_shed = default_account

        accounts = accounts_effective
        default_account = resolve_default_account(default_after_load_shed, accounts_effective)
        request.runlog.safe_event(
            "project_guard",
            "degraded",
            message="half-open probe mode load shedding",
            data=_safe_runlog_data(
                {
                    "mode": guard_admission.get("mode"),
                    "accounts_before": request.accounts,
                    "accounts_after": accounts_effective,
                }
            ),
        )

    market_cfg = str(request.market_config or "auto").strip().lower()
    if market_cfg in ("hk", "us"):
        try:
            base_cfg = dict(base_cfg)
            syms = resolve_watchlist_config(base_cfg)
            market_symbols = [
                it
                for it in syms
                if isinstance(it, dict) and (it.get("broker") == market_cfg.upper())
            ]
            set_watchlist_config(base_cfg, market_symbols)
        except Exception:
            pass

    schedule_cfg = base_cfg.get("schedule", {}) or {}
    bj_tz = ZoneInfo(schedule_cfg.get("beijing_timezone", "Asia/Shanghai"))

    def failed_outcomes(target_accounts: list[str]) -> list[dict[str, Any]]:
        shed_ids = {acct.strip().lower() for acct in shed_accounts if acct.strip()}
        rows: list[dict[str, Any]] = []
        for acct in sorted(set(target_accounts)):
            if acct.strip().lower() in shed_ids:
                rows.append(
                    {
                        "account": acct,
                        "scan_ok": None,
                        "scan_status": "skipped",
                        "notify_failed": False,
                        "failure_notification_confirmed": False,
                    }
                )
            else:
                rows.append(
                    {
                        "account": acct,
                        "scan_ok": False,
                        "notify_failed": False,
                        "failure_notification_confirmed": False,
                    }
                )
        return rows

    # Leave probe/config errors to the fail-closed watchdog boundary below.
    probes: list[tuple[str, int, str, tuple[str, ...], str]] = []
    try:
        probes = required_opend_probes(
            base_cfg,
            accounts,
            resolve_watchlist_config=resolve_watchlist_config,
            is_futu_fetch_source=is_futu_fetch_source,
        )
        needs_opend = bool(probes)
    except PluginUnavailableError as exc:
        request.runlog.safe_event("run_end", "error", error_code=exc.code, message=str(exc))
        request.complete_tick_idempotency_fn(
            status="failed",
            message=str(exc),
            ok=False,
            error_code=exc.code,
            rc=2,
            account_outcomes=failed_outcomes(original_accounts),
        )
        return outcome(False, 2)
    except Exception:
        needs_opend = False

    phone_verify_pending = needs_opend and request.is_opend_phone_verify_pending_fn(request.base)
    pending_snapshot: dict[str, Any] = {
        "pending": False,
        "global_pending": False,
        "version": None,
        "detected_at_utc": None,
        "detail": "",
        "entries": {},
    }
    paused_phone_verify_accounts: dict[str, dict[str, Any]] = {}
    if phone_verify_pending:
        if request.is_opend_phone_verify_pending_fn is is_opend_phone_verify_pending:
            pending_snapshot = read_opend_phone_verify_pending_state(request.base)
        else:
            pending_snapshot = {
                "pending": True,
                "global_pending": True,
                "version": None,
                "detected_at_utc": None,
                "detail": "",
                "entries": {},
            }
        entries = pending_snapshot.get("entries") or {}
        shared_probes = [probe for probe in probes if probe[2] != "broker"]
        broker_probes = [probe for probe in probes if probe[2] == "broker"]
        shared_pending = bool(pending_snapshot.get("global_pending")) or any(
            opend_probe_scope_id(capability=probe[2], host=probe[0], port=probe[1]) in entries
            for probe in shared_probes
        )
        if shared_pending:
            if not request.opend_phone_verify_continue:
                request.audit_helper.audit(
                    "guard",
                    "opend_phone_verify_pending",
                    status="error",
                    error_code="OPEND_NEEDS_PHONE_VERIFY",
                )
                request.runlog.safe_event(
                    "run_end",
                    "error",
                    error_code="OPEND_NEEDS_PHONE_VERIFY",
                    message="opend phone verify pending; paused until user confirmation",
                )
                request.audit_helper.guard_mark_failure(
                    "OPEND_NEEDS_PHONE_VERIFY",
                    "opend_phone_verify_pending",
                )
                request.complete_tick_idempotency_fn(
                    status="failed",
                    message="opend_phone_verify_pending",
                    ok=False,
                    error_code="OPEND_NEEDS_PHONE_VERIFY",
                    rc=2,
                    account_outcomes=failed_outcomes(original_accounts),
                )
                return outcome(False, 2)
        else:
            owners_by_probe = _broker_probe_owners(base_cfg, accounts) if broker_probes else {}
            for probe in broker_probes:
                sid = opend_probe_scope_id(
                    capability="broker",
                    host=probe[0],
                    port=probe[1],
                    account_ids=probe[3],
                    trd_env=probe[4],
                )
                if sid not in entries:
                    continue
                entry = entries[sid]
                for acct in owners_by_probe.get(probe) or accounts:
                    paused_phone_verify_accounts[acct] = {
                        "scope_id": sid,
                        "host": probe[0],
                        "port": probe[1],
                        "trd_env": probe[4],
                        "account_ids": probe[3],
                        "detail": str(entry.get("detail") or ""),
                    }
            if not request.opend_phone_verify_continue and paused_phone_verify_accounts:
                if accounts and all(acct in paused_phone_verify_accounts for acct in accounts):
                    request.audit_helper.audit(
                        "guard",
                        "opend_phone_verify_pending",
                        status="error",
                        error_code="OPEND_NEEDS_PHONE_VERIFY",
                    )
                    request.runlog.safe_event(
                        "run_end",
                        "error",
                        error_code="OPEND_NEEDS_PHONE_VERIFY",
                        message="opend phone verify pending; paused until user confirmation",
                    )
                    request.audit_helper.guard_mark_failure(
                        "OPEND_NEEDS_PHONE_VERIFY",
                        "opend_phone_verify_pending",
                    )
                    request.complete_tick_idempotency_fn(
                        status="failed",
                        message="opend_phone_verify_pending",
                        ok=False,
                        error_code="OPEND_NEEDS_PHONE_VERIFY",
                        rc=2,
                        account_outcomes=failed_outcomes(original_accounts),
                    )
                    return outcome(False, 2)
            elif request.opend_phone_verify_continue:
                paused_phone_verify_accounts = {}

    watchdog_outcome = run_multi_tick_watchdog(
        base=request.base,
        base_cfg=base_cfg,
        accounts=accounts,
        no_send=request.no_send,
        vpy=request.vpy,
        runlog=request.runlog,
        safe_data_fn=_safe_runlog_data,
        utc_now_fn=utc_now,
        audit_fn=request.audit_helper.audit,
        on_guard_failure=request.audit_helper.guard_mark_failure,
        run_opend_watchdog=request.run_opend_watchdog_fn,
        parse_last_json_obj=parse_last_json_obj,
        classify_failure=classify_failure,
        resolve_watchlist_config=resolve_watchlist_config,
        is_futu_fetch_source=is_futu_fetch_source,
        resolve_multi_tick_engine_entrypoint=resolve_multi_tick_engine_entrypoint,
        build_opend_unhealthy_execution_plan=build_opend_unhealthy_execution_plan,
        mark_opend_phone_verify_pending=request.mark_opend_phone_verify_pending_fn,
        send_opend_alert=request.send_opend_alert_fn,
        send_opend_recovery_notice=request.send_opend_recovery_notice_fn,
        state_repo=state_repo,
        allow_operational_side_effects=request.allow_operational_side_effects,
        paused_phone_verify_accounts=(
            paused_phone_verify_accounts if paused_phone_verify_accounts else None
        ),
    )
    blocked_accounts = dict(watchdog_outcome.blocked_accounts or {})
    if not watchdog_outcome.should_continue:
        primary_error_code = next(
            (
                str(info.get("error_code") or "").strip()
                for info in blocked_accounts.values()
                if isinstance(info, dict) and str(info.get("error_code") or "").strip()
            ),
            "WATCHDOG_EXCEPTION" if watchdog_outcome.return_code else None,
        )
        request.complete_tick_idempotency_fn(
            status=("failed" if watchdog_outcome.return_code else "skipped"),
            message="watchdog_blocked",
            ok=(watchdog_outcome.return_code == 0),
            error_code=primary_error_code,
            rc=(watchdog_outcome.return_code if watchdog_outcome.return_code else None),
            account_outcomes=(failed_outcomes(original_accounts) if watchdog_outcome.return_code else None),
        )
        return outcome(False, watchdog_outcome.return_code, blocked_accounts=blocked_accounts)

    if blocked_accounts:
        blocked_ids = {str(acct).strip().lower() for acct in blocked_accounts}
        healthy_accounts = [
            acct for acct in accounts if str(acct).strip().lower() not in blocked_ids
        ]
        active_account_ids = {str(acct).strip().lower() for acct in healthy_accounts}
        default_account_id = str(default_account or "").strip().lower()
        default_after_isolation = (
            default_account if default_account_id in active_account_ids else None
        )
        accounts = healthy_accounts
        default_account = resolve_default_account(default_after_isolation, healthy_accounts)

    if phone_verify_pending and request.opend_phone_verify_continue:
        verified_scopes = set(watchdog_outcome.verified_probe_scope_ids)
        can_clear_global = False
        if (
            bool(pending_snapshot.get("global_pending"))
            and not bool(pending_snapshot.get("unreadable"))
            and not load_shed_applied
            and not blocked_accounts
        ):
            try:
                configured_accounts = resolve_configured_accounts(request.base_cfg)
                full_accounts = configured_accounts if configured_accounts else list(original_accounts)
                ran_account_set = {acct.strip().lower() for acct in accounts if acct.strip()}
                full_account_set = {acct.strip().lower() for acct in full_accounts if acct.strip()}
                if full_account_set <= ran_account_set:
                    full_probes = required_opend_probes(
                        request.base_cfg,
                        full_accounts,
                        resolve_watchlist_config=resolve_watchlist_config,
                        is_futu_fetch_source=is_futu_fetch_source,
                        require_installed_broker_plugin=False,
                    )
                    full_scope_ids = {
                        opend_probe_scope_id(
                            capability=probe[2],
                            host=probe[0],
                            port=probe[1],
                            account_ids=probe[3],
                            trd_env=probe[4],
                        )
                        for probe in full_probes
                    }
                    can_clear_global = bool(full_scope_ids) and (full_scope_ids <= verified_scopes)
            except Exception:
                can_clear_global = False
        if request.clear_opend_phone_verify_pending_fn is clear_opend_phone_verify_pending:
            expected_tokens = {
                sid: entry.get("token")
                for sid, entry in (pending_snapshot.get("entries") or {}).items()
                if isinstance(entry, dict)
            }
            try:
                clear_opend_phone_verify_pending(
                    request.base,
                    verified_scope_ids=verified_scopes,
                    expected_version=pending_snapshot.get("version"),
                    expected_detected_at_utc=pending_snapshot.get("detected_at_utc"),
                    expected_detail=pending_snapshot.get("detail"),
                    expected_entry_tokens=expected_tokens,
                    clear_global=can_clear_global,
                )
            except Exception as exc:
                request.audit_helper.audit(
                    "write",
                    "clear_opend_phone_verify_pending_failed",
                    status="error",
                    error_code="OPEND_ALERT_INFRA_FAILED",
                    message=f"{type(exc).__name__}: {exc}",
                )
                request.runlog.safe_event(
                    "watchdog",
                    "error",
                    error_code="OPEND_PHONE_VERIFY_MARKER_CLEAR_FAILED",
                    message=f"{type(exc).__name__}: {exc}",
                )
        elif not blocked_accounts:
            pending_entry_ids = set(pending_snapshot.get("entries") or {})
            if can_clear_global or (
                not pending_snapshot.get("global_pending")
                and pending_entry_ids
                and pending_entry_ids <= verified_scopes
            ):
                request.clear_opend_phone_verify_pending_fn(request.base)

    return outcome(
        True,
        watchdog_outcome.return_code if blocked_accounts else 0,
        blocked_accounts=blocked_accounts,
    )
