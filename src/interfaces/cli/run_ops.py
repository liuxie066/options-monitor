from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response
from domain.domain.daily_decision_brief import effective_daily_brief_actionability
from src.application.daily_decision_brief_renderer import render_query_brief
from src.application.daily_decision_brief_repository import read_run_daily_decision_brief
from src.application.multi_account_tick import run_tick
from src.application.multi_account_tick import TickExecutionResult, execute_tick
from src.application.notification_perception_read import read_notification_perception_events
from src.application.tick_cron import run_tick_cron
from src.application.service_failure_alert import alert_failed_service, check_trade_intake_heartbeat
from src.interfaces.cli.cli_runtime import (
    emit_json,
    explicit_runtime_root,
    is_json_mode,
    is_no_local_env_file,
)
from src.interfaces.cli.trade_intake_ops import _trade_intake_argv as _trade_intake_argv, add_trade_intake_command


def _dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _print(payload: dict[str, Any]) -> int:
    return emit_json(payload)


def add_run_commands(subparsers: Any) -> None:
    run = subparsers.add_parser("run", help="run long-lived workflows")
    run_sub = run.add_subparsers(dest="run_command", required=True)
    tick = run_sub.add_parser("tick", help="multi-account scan orchestration; direct/manual runs do not auto-send ordinary Tick notifications")
    tick.add_argument("--config", required=True)
    tick.add_argument("--accounts", nargs="+", default=None)
    tick.add_argument("--symbols", nargs="+", default=None)
    tick.add_argument("--default-account", default=None)
    tick.add_argument("--market-config", default="auto", choices=["auto", "hk", "us", "all"])
    tick.add_argument("--no-send", action="store_true")
    tick.add_argument(
        "--experience",
        action="store_true",
        help="run a non-executable simulated-account experience scan; requires --no-send",
    )
    tick.add_argument("--smoke", action="store_true")
    tick.add_argument("--force", action="store_true", help="force scanning outside normal run points; does not auto-send ordinary Tick notifications")
    tick.add_argument("--debug", action="store_true")
    tick.add_argument("--opend-phone-verify-continue", action="store_true")
    tick.add_argument("--allow-stale-config", action="store_true")
    tick_cron = run_sub.add_parser("tick-cron", help="cron-safe tick wrapper with lock, timeout, and trigger diagnostics")
    tick_cron.add_argument("--market", required=True, choices=("us", "hk"))
    tick_cron.add_argument("--accounts", nargs="+", default=None)
    tick_cron.add_argument("--symbols", nargs="+", default=None)
    tick_cron.add_argument("--timeout", dest="timeout_seconds", type=int, default=600)
    tick_cron.add_argument("--config", default=None)
    tick_cron.add_argument("--lock-path", default=None)
    tick_cron.add_argument("--trigger-job-id", default=None)
    tick_cron.add_argument("--trigger-job-name", default=None)
    tick_cron.add_argument("--trigger-schedule", default=None)
    tick_cron.add_argument("--dry-run-command", action="store_true")
    tick_cron.add_argument("--no-send", action="store_true")
    tick_cron.add_argument("--force", action="store_true")
    tick_cron.add_argument("--debug", action="store_true")
    tick_cron.add_argument("--allow-stale-config", action="store_true")
    failure_alert = run_sub.add_parser("service-failure-alert", help="report a failed managed service")
    failure_alert.add_argument("--unit", required=True)
    failure_alert.add_argument("--market", required=True, choices=("us", "hk"))
    failure_alert.add_argument("--config", required=True)
    failure_alert.add_argument("--runtime-root", required=True)
    heartbeat_check = run_sub.add_parser("trade-intake-heartbeat-check", help="alert on a stale trade intake heartbeat")
    heartbeat_check.add_argument("--unit", required=True)
    heartbeat_check.add_argument("--market", required=True, choices=("us", "hk"))
    heartbeat_check.add_argument("--config", required=True)
    heartbeat_check.add_argument("--runtime-root", required=True)
    add_trade_intake_command(run_sub)


def _tick_argv(args: argparse.Namespace) -> list[str]:
    tick_argv: list[str] = ["--config", str(args.config)]
    if args.accounts:
        tick_argv.extend(["--accounts", *[str(x) for x in args.accounts]])
    if args.symbols:
        tick_argv.extend(["--symbols", ",".join(str(x) for x in args.symbols)])
    if args.default_account:
        tick_argv.extend(["--default-account", str(args.default_account)])
    if args.market_config:
        tick_argv.extend(["--market-config", str(args.market_config)])
    if args.no_send:
        tick_argv.append("--no-send")
    if args.experience:
        tick_argv.append("--experience")
    if args.smoke:
        tick_argv.append("--smoke")
    if args.force:
        tick_argv.append("--force")
    if args.debug:
        tick_argv.append("--debug")
    if args.opend_phone_verify_continue:
        tick_argv.append("--opend-phone-verify-continue")
    if args.allow_stale_config:
        tick_argv.append("--allow-stale-config")
    return tick_argv


def _verify_run_briefs(
    *,
    base: Path | None,
    run_id: str | None,
    market: str | None,
    accounts: list[str],
    scheduler_skipped_accounts: list[str],
    rc: int,
) -> dict[str, Any]:
    if base is None or not run_id or not market or not accounts:
        return {
            "status": "unverified",
            "reason": "run_scope_unbound",
            "verified_accounts": [],
            "missing_accounts": list(accounts),
            "failed_accounts": [],
            "artifact_verification": {},
        }
    verified: list[str] = []
    missing: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    per_account: dict[str, Any] = {}
    market_upper = str(market).strip().upper()
    for account in accounts:
        data = read_run_daily_decision_brief(
            base=base, account=account, market=market_upper, run_id=run_id,
        )
        if not data.get("available"):
            if rc == 0 and data.get("reason") == "not_found" and account in scheduler_skipped_accounts:
                skipped.append(account)
                per_account[account] = {"status": "skipped", "reason": "scheduler_skipped"}
            else:
                missing.append(account)
                per_account[account] = {"status": "missing", "reason": data.get("reason")}
            continue
        if data.get("reason") == "scan_failed":
            failed.append(account)
            per_account[account] = {"status": "failed", "reason": "scan_failed"}
            continue
        brief = data.get("brief") or {}
        verified.append(account)
        per_account[account] = {
            "status": "verified",
            "brief_status": brief.get("status"),
            "revision": brief.get("revision"),
        }
    if failed:
        status = "partial" if verified else "failed"
        reason = "scan_failed"
    elif missing:
        status = "partial" if verified else "unverified"
        reason = "missing_or_corrupt_brief"
    elif verified:
        status = "verified"
        reason = None
    elif skipped:
        status = "skipped"
        reason = "scheduler_skipped"
    else:
        status = "unverified"
        reason = "no_accounts"
    return {
        "status": status,
        "reason": reason,
        "verified_accounts": verified,
        "missing_accounts": missing,
        "failed_accounts": failed,
        "artifact_verification": per_account,
    }


def _is_ambiguous_notify_failure(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    status_val = str(item.get("status") or "").strip().lower()
    return status_val in {"unknown", "ambiguous"} or item.get("ambiguous_send") is True


def _tick_notification_stage(result: TickExecutionResult) -> dict[str, Any]:
    sent = list(result.sent_accounts)
    explicit_failures = [item for item in result.notify_failures if not _is_ambiguous_notify_failure(item)]
    ambiguous_from_failures = {
        str(item.get("account") or "").strip()
        for item in result.notify_failures
        if _is_ambiguous_notify_failure(item) and str(item.get("account") or "").strip()
    }
    ambiguous = sorted(set(result.ambiguous_accounts) | ambiguous_from_failures)
    ambiguous_set = set(ambiguous)
    failed_accounts = sorted({
        str(item.get("account") or "").strip()
        for item in explicit_failures
        if isinstance(item, dict)
        and str(item.get("account") or "").strip()
        and str(item.get("account") or "").strip() not in ambiguous_set
    } | {
        str(item).strip()
        for item in explicit_failures
        if isinstance(item, str) and str(item).strip() and str(item).strip() not in ambiguous_set
    })
    failure_alerts = list(result.failure_alert_sent_accounts)
    if result.experience:
        return {
            "status": "not_applicable",
            "reason": "experience_mode",
            "sent_accounts": [],
            "failed_accounts": [],
            "ambiguous_accounts": [],
            "failure_alert_sent_accounts": [],
        }
    if result.no_send:
        return {
            "status": "not_applicable",
            "reason": "no_send",
            "sent_accounts": [],
            "failed_accounts": [],
            "ambiguous_accounts": [],
            "failure_alert_sent_accounts": failure_alerts,
        }
    if result.notification_skip_reason:
        reason = result.notification_skip_reason
        if reason == "non_scheduled_ordinary_notification_disabled":
            reason = "manual_no_auto_send"
        return {
            "status": "skipped",
            "reason": reason,
            "sent_accounts": sent,
            "failed_accounts": failed_accounts,
            "ambiguous_accounts": ambiguous,
            "failure_alert_sent_accounts": failure_alerts,
        }
    if failed_accounts or explicit_failures:
        status = "partial_failed" if sent else "send_failed"
        reason = "notify_failed"
    elif ambiguous:
        status = "ambiguous"
        reason = "partial_ambiguous_delivery" if sent else "ambiguous_delivery"
    elif sent:
        status = "sent_confirmed"
        reason = None
    elif failure_alerts:
        status = "skipped"
        reason = "failure_alert_only"
    elif not result.run_created:
        status = "not_applicable"
        reason = "run_not_created"
    else:
        status = "unverified"
        reason = "no_delivery_evidence_recorded"
    return {
        "status": status,
        "reason": reason,
        "sent_accounts": sent,
        "failed_accounts": failed_accounts,
        "ambiguous_accounts": ambiguous,
        "failure_alert_sent_accounts": failure_alerts,
    }


def _build_tick_json_response(result: TickExecutionResult, *, smoke: bool) -> tuple[dict[str, Any], int]:
    accounts = list(result.accounts)
    skipped = list(result.scheduler_skipped_accounts)
    accepted = {
        "status": "accepted" if result.run_created else "rejected",
        "invocation_kind": "tick",
        "run_created": bool(result.run_created),
        "wrapper_run_id": None,
        "run_id": result.run_id,
        "market": result.market,
        "accounts": accounts,
        "scheduler_skipped_accounts": skipped,
    }
    if not result.run_created:
        persisted = {
            "status": "not_applicable",
            "reason": "run_not_created",
            "verified_accounts": [],
            "missing_accounts": [],
            "failed_accounts": [],
            "artifact_verification": {},
        }
        rc = result.rc or 2
    elif result.experience:
        persisted = {
            "status": "verified" if (result.rc == 0 and result.experience_completed) else "failed",
            "reason": None if (result.rc == 0 and result.experience_completed) else "experience_incomplete",
            "verified_accounts": accounts if result.experience_completed else [],
            "missing_accounts": [] if result.experience_completed else accounts,
            "failed_accounts": [] if result.experience_completed else accounts,
            "artifact_verification": {"experience_completed": bool(result.experience_completed)},
        }
        rc = result.rc or (0 if result.experience_completed else 2)
    elif smoke:
        persisted = {
            "status": "not_applicable",
            "reason": "smoke_mode",
            "verified_accounts": [],
            "missing_accounts": [],
            "failed_accounts": [],
            "artifact_verification": {},
        }
        rc = result.rc
    else:
        persisted = _verify_run_briefs(
            base=result.runtime_root,
            run_id=result.run_id,
            market=result.market,
            accounts=accounts,
            scheduler_skipped_accounts=skipped,
            rc=result.rc,
        )
        complete = persisted["status"] in {"verified", "skipped"}
        rc = result.rc or (0 if complete else 2)

    notification = _tick_notification_stage(result)
    ok = rc == 0
    error = (
        build_error_payload(AgentToolError(code="TICK_EXEC_FAILED", message=result.error or f"tick exited with rc={rc}"))
        if not ok
        else None
    )
    payload = build_response(
        tool_name="run.tick",
        ok=ok,
        data={
            "rc": rc,
            "run_created": bool(result.run_created),
            "run_id": result.run_id,
            "market": result.market,
            "accounts": accounts,
            "experience": bool(result.experience),
            "experience_completed": bool(result.experience_completed),
            "scheduler_skipped_accounts": skipped,
            "error_message": result.error,
        },
        error=error,
    )
    payload["execution_stages"] = {
        "accepted": accepted,
        "persisted_verified": persisted,
        "notification_delivery": notification,
    }
    return payload, int(rc)


def _tick_cron_notification_stage(
    *,
    base: Path | None,
    inner_run_id: str | None,
    no_send: bool,
    symbols: list[str],
    receipt: dict[str, Any] | None,
    status: str,
) -> dict[str, Any]:
    if status in {"dry_run_plan", "skipped_locked"}:
        return {
            "status": "not_applicable",
            "reason": status,
            "sent_accounts": [],
            "failed_accounts": [],
            "ambiguous_accounts": [],
            "failure_alert_sent_accounts": [],
        }
    if no_send or symbols:
        return {
            "status": "not_applicable",
            "reason": "no_send" if no_send else "symbol_diagnostic_no_send",
            "sent_accounts": [],
            "failed_accounts": [],
            "ambiguous_accounts": [],
            "failure_alert_sent_accounts": [],
        }
    if receipt is None or not inner_run_id or base is None:
        return {
            "status": "unverified",
            "reason": "missing_child_completion_receipt" if status == "returned" else status,
            "sent_accounts": [],
            "failed_accounts": [],
            "ambiguous_accounts": [],
            "failure_alert_sent_accounts": [],
        }

    raw_outcomes = receipt.get("account_outcomes")
    outcomes = [row for row in raw_outcomes if isinstance(row, dict)] if isinstance(raw_outcomes, list) else []
    failure_alerts = sorted({
        str(row.get("account") or "").strip()
        for row in outcomes
        if row.get("failure_notification_confirmed") is True and str(row.get("account") or "").strip()
    })
    receipt_ambiguous = sorted({
        str(row.get("account") or "").strip()
        for row in outcomes
        if (row.get("ambiguous_send") is True or row.get("notify_ambiguous") is True)
        and str(row.get("account") or "").strip()
    })
    receipt_ambiguous_set = set(receipt_ambiguous)
    receipt_notify_failed = sorted({
        str(row.get("account") or "").strip()
        for row in outcomes
        if row.get("notify_failed") is True
        and str(row.get("account") or "").strip()
        and str(row.get("account") or "").strip() not in receipt_ambiguous_set
    })

    sent_accounts: set[str] = set()
    failed_accounts: set[str] = set(receipt_notify_failed)
    ambiguous_accounts: set[str] = set(receipt_ambiguous)
    skipped_reasons: list[str] = []
    reported_failure_count = 0
    try:
        perception = read_notification_perception_events(repo_root=base, run_id=inner_run_id, limit=50)
        events = perception.get("events") if isinstance(perception, dict) else []
    except Exception:
        events = []

    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("event_kind") or "").strip().lower()
        delivery_obj = ev.get("delivery") if isinstance(ev.get("delivery"), dict) else {}
        send_summary = ev.get("send_summary") if isinstance(ev.get("send_summary"), dict) else {}
        report_refs = ev.get("report_refs") if isinstance(ev.get("report_refs"), list) else []

        if kind == "notification_delivery_completed":
            summary_sent = [str(a).strip() for a in (send_summary.get("sent_accounts") or []) if str(a).strip()]
            summary_ambiguous = [str(a).strip() for a in (send_summary.get("ambiguous_accounts") or []) if str(a).strip()]
            for acct_name in summary_ambiguous:
                ambiguous_accounts.add(acct_name)
            ref_sent = [
                str(ref.get("account") or "").strip()
                for ref in report_refs
                if isinstance(ref, dict)
                and str(ref.get("source_kind") or "").strip().lower() != "fixed_failure"
                and str(ref.get("account") or "").strip()
            ]
            for acct_name in summary_sent or ref_sent:
                sent_accounts.add(acct_name)
            try:
                fail_count = int(send_summary.get("failure_count") or 0)
            except (TypeError, ValueError):
                fail_count = 0
            if fail_count > 0:
                reported_failure_count = max(reported_failure_count, fail_count)
            if ev.get("no_send") is True and not summary_sent and fail_count == 0:
                skipped_reasons.append(str(delivery_obj.get("reason") or "no_send"))
            elif delivery_obj.get("should_send") is False and not summary_sent and fail_count == 0:
                skipped_reasons.append(str(delivery_obj.get("reason") or delivery_obj.get("action") or "skipped"))
            continue

        if kind in {"quiet_hours_skipped", "no_account_notification"}:
            reason = str(delivery_obj.get("reason") or kind).strip()
            if reason:
                skipped_reasons.append(reason)
            continue

        if kind == "notification_delivery_decided":
            if delivery_obj.get("should_send") is False or str(delivery_obj.get("action") or "").strip().lower() == "skip":
                reason = str(delivery_obj.get("reason") or delivery_obj.get("action") or "delivery_skipped").strip()
                if reason:
                    skipped_reasons.append(reason)
            continue

        # Fallback for flat synthetic event records (keeps backward compatibility).
        acct = str(ev.get("account") or "").strip()
        delivery_kind = str(ev.get("delivery_kind") or "").strip().lower()
        if delivery_kind == "fixed_failure":
            if acct and kind in {"delivery_confirmed", "sent_confirmed", "sent", "notification_sent"}:
                if acct not in failure_alerts:
                    failure_alerts.append(acct)
            continue
        if kind in {"delivery_confirmed", "sent_confirmed", "sent", "notification_sent"}:
            if acct:
                sent_accounts.add(acct)
        elif kind in {"delivery_failed", "send_failed", "notify_failed", "notification_failed"}:
            if acct:
                failed_accounts.add(acct)
        elif kind in {"delivery_ambiguous", "ambiguous", "send_ambiguous"}:
            if acct:
                ambiguous_accounts.add(acct)
        elif kind in {"delivery_skipped", "skipped", "no_send", "notification_skipped"}:
            reason = str(ev.get("reason") or ev.get("skip_reason") or delivery_obj.get("reason") or kind).strip()
            if reason:
                skipped_reasons.append(reason)

    failure_alerts = sorted(set(failure_alerts))
    ambiguous_list = sorted(ambiguous_accounts)
    ambiguous_set = set(ambiguous_list)
    failed_list = sorted(a for a in failed_accounts if a not in ambiguous_set)
    sent_list = sorted(a for a in sent_accounts if a not in set(failure_alerts) and a not in ambiguous_set)
    unattributed_explicit_failures = max(0, reported_failure_count - len(failed_list) - len(ambiguous_list))

    if failed_list or unattributed_explicit_failures > 0:
        notif_status = "partial_failed" if sent_list else "send_failed"
        reason = "notify_failed"
    elif ambiguous_list:
        notif_status = "ambiguous"
        reason = "partial_ambiguous_delivery" if sent_list else "ambiguous_delivery"
    elif sent_list:
        notif_status = "sent_confirmed"
        reason = None
    elif skipped_reasons:
        notif_status = "skipped"
        reason = skipped_reasons[0]
    elif failure_alerts:
        notif_status = "skipped"
        reason = "failure_alert_only"
    else:
        notif_status = "unverified"
        reason = "no_perception_events_for_inner_run_id"
    return {
        "status": notif_status,
        "reason": reason,
        "sent_accounts": sent_list,
        "failed_accounts": failed_list,
        "ambiguous_accounts": ambiguous_list,
        "failure_alert_sent_accounts": failure_alerts,
    }


def _build_tick_cron_json_response(out: dict[str, Any]) -> tuple[dict[str, Any], int]:
    status = str(out.get("status") or "returned")
    rc = int(out.get("rc", 0))
    wrapper_run_id = out.get("wrapper_run_id")
    receipt = out.get("receipt") if isinstance(out.get("receipt"), dict) else None
    inner_run_id = str(receipt.get("inner_run_id") or "").strip() or None if receipt else None
    runtime_root_raw = out.get("runtime_root")
    base = Path(runtime_root_raw) if runtime_root_raw else None
    market = str(out.get("market") or "").upper() or None
    accounts = list(out.get("accounts") or [])
    symbols = list(out.get("symbols") or [])
    no_send = bool(out.get("no_send", False))

    if status == "dry_run_plan":
        accepted_status = "dry_run_plan"
        run_created = False
    elif status == "skipped_locked":
        accepted_status = "skipped_locked"
        run_created = False
    elif status in {"preflight_failed", "start_failed"}:
        accepted_status = "rejected"
        run_created = bool(wrapper_run_id)
    else:
        accepted_status = "accepted"
        run_created = bool(wrapper_run_id)

    accepted = {
        "status": accepted_status,
        "invocation_kind": "tick_cron",
        "run_created": run_created,
        "wrapper_run_id": wrapper_run_id,
        "run_id": inner_run_id,
        "market": market,
        "accounts": accounts,
        "scheduler_skipped_accounts": [],
    }

    if status in {"dry_run_plan", "skipped_locked"}:
        persisted = {
            "status": "not_applicable",
            "reason": status,
            "verified_accounts": [],
            "missing_accounts": [],
            "failed_accounts": [],
            "artifact_verification": {},
        }
    elif status in {"preflight_failed", "start_failed"}:
        persisted = {
            "status": "failed",
            "reason": out.get("error_code") or status,
            "verified_accounts": [],
            "missing_accounts": accounts,
            "failed_accounts": accounts,
            "artifact_verification": {},
        }
    elif receipt is not None and inner_run_id and base is not None:
        persisted = _verify_run_briefs(
            base=base,
            run_id=inner_run_id,
            market=market,
            accounts=list(receipt.get("accounts") or accounts),
            scheduler_skipped_accounts=[],
            rc=rc,
        )
    else:
        persisted = {
            "status": "unverified",
            "reason": out.get("error_code") or "missing_child_completion_receipt",
            "verified_accounts": [],
            "missing_accounts": accounts,
            "failed_accounts": [],
            "artifact_verification": {},
        }

    notification = _tick_cron_notification_stage(
        base=base,
        inner_run_id=inner_run_id,
        no_send=no_send,
        symbols=symbols,
        receipt=receipt,
        status=status,
    )
    ok = rc == 0
    error = (
        build_error_payload(
            AgentToolError(
                code=str(out.get("error_code") or "TICK_CRON_FAILED"),
                message=str(out.get("error_message") or f"tick-cron exited with rc={rc}"),
            )
        )
        if not ok
        else None
    )
    payload = build_response(
        tool_name="run.tick-cron",
        ok=ok,
        data={
            "rc": rc,
            "status": status,
            "market": out.get("market"),
            "config_path": out.get("config_path"),
            "accounts": accounts,
            "symbols": symbols,
            "timeout_seconds": out.get("timeout_seconds"),
            "lock_path": out.get("lock_path"),
            "trigger_env": out.get("trigger_env"),
            "command": out.get("command"),
            "wrapper_run_id": wrapper_run_id,
            "inner_run_id": inner_run_id,
        },
        error=error,
    )
    payload["execution_stages"] = {
        "accepted": accepted,
        "persisted_verified": persisted,
        "notification_delivery": notification,
    }
    return payload, rc


def handle_run_command(
    args: argparse.Namespace,
    *,
    run_tick_fn: Callable[[list[str]], int] = run_tick,
    run_tick_cron_fn: Callable[..., int | dict[str, Any]] = run_tick_cron,
    run_trade_intake_fn: Callable[[list[str]], int] | None = None,
) -> int:
    if args.run_command == "tick":
        if run_tick_fn is not run_tick:
            if not is_json_mode():
                return int(run_tick_fn(_tick_argv(args)))
            rc = int(run_tick_fn(_tick_argv(args)))
            result = TickExecutionResult(rc=rc, run_created=False, no_send=bool(args.no_send))
            payload, final_rc = _build_tick_json_response(result, smoke=bool(args.smoke))
            emit_json(payload)
            return final_rc
        result = execute_tick(_tick_argv(args))
        if is_json_mode():
            payload, final_rc = _build_tick_json_response(result, smoke=bool(args.smoke))
            emit_json(payload)
            return final_rc
        display_rc = _display_tick_result(result)
        return result.rc if args.smoke else display_rc

    if args.run_command == "tick-cron":
        cron_kwargs: dict[str, Any] = {
            "market": args.market,
            "accounts": args.accounts,
            "symbols": args.symbols,
            "timeout_seconds": args.timeout_seconds,
            "config_path": args.config,
            "lock_path": args.lock_path,
            "trigger_job_id": args.trigger_job_id,
            "trigger_job_name": args.trigger_job_name,
            "trigger_schedule": args.trigger_schedule,
            "dry_run_command": bool(args.dry_run_command),
            "no_send": bool(args.no_send),
            "force": bool(args.force),
            "debug": bool(args.debug),
            "allow_stale_config": bool(args.allow_stale_config),
        }
        if run_tick_cron_fn is run_tick_cron:
            if is_json_mode():
                cron_kwargs.update(
                    return_result=True,
                    redirect_child_stdout_to_stderr=True,
                    propagate_runtime_root_arg=True,
                    inherit_no_local_env_file=is_no_local_env_file(),
                )
            elif explicit_runtime_root() or is_no_local_env_file():
                cron_kwargs.update(
                    propagate_runtime_root_arg=True,
                    inherit_no_local_env_file=is_no_local_env_file(),
                )
        out = run_tick_cron_fn(**cron_kwargs)
        if is_json_mode():
            if isinstance(out, dict) and "rc" in out and "status" in out:
                payload, final_rc = _build_tick_cron_json_response(out)
                emit_json(payload)
                return final_rc
            if isinstance(out, dict):
                return _print(build_response(tool_name="run.tick-cron", ok=True, data=out))
            rc = int(out)
            synthetic = {
                "rc": rc,
                "status": "returned" if rc == 0 else ("timeout" if rc == 124 else "returned"),
                "market": args.market,
                "config_path": args.config,
                "accounts": list(args.accounts or []),
                "symbols": list(args.symbols or []),
                "no_send": bool(args.no_send),
            }
            payload, final_rc = _build_tick_cron_json_response(synthetic)
            emit_json(payload)
            return final_rc
        if isinstance(out, dict):
            return _print(build_response(tool_name="run.tick-cron", ok=True, data=out))
        return int(out)

    if args.run_command == "trade-intake":
        if run_trade_intake_fn is None:
            from src.application.trades.process_supervisor import run_trade_intake_process as run_trade_intake_fn

        return int(run_trade_intake_fn(_trade_intake_argv(args)))

    if args.run_command == "service-failure-alert":
        return alert_failed_service(
            unit=args.unit, market=args.market, config_path=args.config,
            runtime_root=args.runtime_root,
        )

    if args.run_command == "trade-intake-heartbeat-check":
        return check_trade_intake_heartbeat(
            unit=args.unit, market=args.market, config_path=args.config,
            runtime_root=args.runtime_root,
        )

    raise AgentToolError(code="INPUT_ERROR", message=f"unsupported run command: {args.run_command}")


def _display_tick_result(result: TickExecutionResult) -> int:
    """Keep execution failures; unreadable/unfinished human results also fail."""
    if not result.run_created:
        sys.stdout.write(f"本次未创建运行（退出码 {result.rc}）。\n")
        if result.error:
            sys.stdout.write(result.error + "\n")
        return result.rc or 2
    state = "执行结束" if result.rc == 0 else "执行失败／未完成"
    sys.stdout.write(f"本次{state}｜运行 {result.run_id}｜退出码 {result.rc}\n")
    if result.error:
        sys.stdout.write(result.error + "\n")
    if result.experience:
        state = "完成" if result.rc == 0 and result.experience_completed else "失败／未完成"
        sys.stdout.write(
            f"模拟体验{state}｜账户 {', '.join(result.accounts)}｜市场 {result.market or '未知'}\n"
            "体验结果使用模拟假设，不代表真实账户容量；本次不生成普通决策简报。\n"
        )
        return result.rc or (0 if result.experience_completed else 2)
    if result.runtime_root is None or result.run_id is None or result.market is None:
        sys.stdout.write("本次结果来源不可用：运行范围未完整绑定。\n")
        return result.rc or 2
    now = datetime.now(timezone.utc)
    complete = bool(result.accounts)
    for account in result.accounts:
        data = read_run_daily_decision_brief(
            base=result.runtime_root, account=account, market=result.market, run_id=result.run_id,
        )
        if not data["available"]:
            if (result.rc == 0 and data["reason"] == "not_found"
                    and account in result.scheduler_skipped_accounts):
                sys.stdout.write(f"账户 {account}｜{result.market}｜本次调度跳过，无需生成新扫描结果。\n")
                continue
            complete = False
            sys.stdout.write(f"账户 {account}｜{result.market}｜本次结果来源不可用（{data['reason']}）。\n")
            continue
        brief = dict(data["brief"])
        brief["actionability"] = effective_daily_brief_actionability(brief, now_utc=now)
        if data["reason"] == "scan_failed":
            complete = False
            brief["actionability"] = "blocked"
            sys.stdout.write(f"账户 {account}｜本次扫描失败。\n")
        elif brief.get("status") == "degraded":
            sys.stdout.write(f"账户 {account}｜本次部分数据不可用，候选结果不完整；请查看简报缺口。\n")
        sys.stdout.write(render_query_brief(brief, context={"query_time_utc": now.isoformat()}).rstrip() + "\n")
    sys.stdout.write("阅读提示｜多个候选共享现金，最多手数不能相加；年化非收益承诺，估算非成交，请自行复核。\n")
    return result.rc or (0 if complete else 2)
