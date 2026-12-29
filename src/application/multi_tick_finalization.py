from __future__ import annotations

from typing import Any, Callable

from domain.domain import build_no_account_notification_payloads, build_shared_last_run_payload
from src.application.cron_runtime import build_run_end_payload, build_shared_last_run_meta


def merge_scan_outcomes(tick_metrics: dict[str, Any], qualifications: dict[str, bool]) -> None:
    """Business qualification cannot erase a known execution failure or scope."""
    outcomes = dict(tick_metrics.get("scan_outcomes") or {})
    for account, reliable in qualifications.items():
        outcomes[account] = False if outcomes.get(account) is False else reliable
    tick_metrics["scan_outcomes"] = outcomes


def failed_scan_accounts(tick_metrics: dict[str, Any]) -> list[str]:
    return sorted(account for account, reliable in (tick_metrics.get("scan_outcomes") or {}).items() if reliable is False)


def _watchdog_blocked_accounts(tick_metrics: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = tick_metrics.get("watchdog_blocked_accounts")
    if not isinstance(raw, dict):
        return {}
    return {
        str(account): dict(info) if isinstance(info, dict) else {}
        for account, info in raw.items()
        if str(account).strip()
    }


def _primary_watchdog_blocked_error_code(tick_metrics: dict[str, Any]) -> str | None:
    blocked = _watchdog_blocked_accounts(tick_metrics)
    for info in blocked.values():
        code = str(info.get("error_code") or "").strip()
        if code:
            return code
    return "OPEND_API_ERROR" if blocked else None


def _record_finalize_degraded(
    *,
    runlog,
    run_id: str,
    safe_data_fn: Callable[[dict[str, Any]], dict[str, Any]],
    audit_fn: Callable[..., Any],
    action: str,
    exc: Exception,
    account: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    payload = {
        "action": action,
        "error": str(exc),
    }
    if account:
        payload["account"] = str(account)
    if extra:
        payload.update(extra)
    try:
        audit_kwargs: dict[str, Any] = {
            "run_id": run_id,
            "status": "error",
            "message": str(exc),
        }
        if account:
            audit_kwargs["account"] = str(account)
        if extra:
            audit_kwargs["extra"] = dict(extra)
        audit_fn("write", action, **audit_kwargs)
    except Exception:
        pass
    runlog.safe_event(
        "finalize",
        "degraded",
        message=(f"{action} failed" + (f" for {account}" if account else "")),
        data=safe_data_fn(payload),
    )


def finalize_no_account_notification(
    *,
    base,
    run_id: str,
    runlog,
    results: list[Any],
    tick_metrics: dict[str, Any],
    no_send: bool,
    state_repo,
    utc_now_fn: Callable[[], str],
    audit_fn: Callable[..., Any],
    safe_data_fn: Callable[[dict[str, Any]], dict[str, Any]],
    on_success: Callable[[], Any],
    reason: str = "no_account_notification",
    run_end_outcome: str = "ok",
    error_code: str | None = None,
    return_code: int = 0,
) -> int:
    failed_accounts = failed_scan_accounts(tick_metrics)
    watchdog_blocked = _watchdog_blocked_accounts(tick_metrics)
    watchdog_error_code = _primary_watchdog_blocked_error_code(tick_metrics)
    non_watchdog_scan_failures = [
        account for account in failed_accounts if account not in watchdog_blocked
    ]
    if failed_accounts or watchdog_blocked:
        run_end_outcome = "error"
        if not error_code:
            error_code = (
                "SCAN_FAILED"
                if non_watchdog_scan_failures
                else watchdog_error_code or "SCAN_FAILED"
            )
        return_code = 2 if watchdog_blocked else (return_code or 1)
    outcome = str(run_end_outcome or "ok").strip().lower()
    audit_status = "error" if outcome == "error" else "skip"
    notify_message = "no account notification content" if reason == "no_account_notification" else reason
    notify_event_kwargs: dict[str, Any] = {"message": notify_message}
    if error_code:
        notify_event_kwargs["error_code"] = error_code
    runlog.safe_event("notify", audit_status, **notify_event_kwargs)
    shared_payload, account_payloads = build_no_account_notification_payloads(
        now_utc_fn=utc_now_fn,
        results=results,
        run_dir=str(tick_metrics.get("run_dir") or ""),
        reason=reason,
        error_code=error_code,
    )
    shared_payload["scan_outcomes"] = dict(tick_metrics.get("scan_outcomes") or {})
    try:
        state_repo.write_shared_last_run(base, shared_payload)
        audit_fn("write", "write_shared_last_run", run_id=run_id, status=audit_status, message=reason)
    except Exception as exc:
        _record_finalize_degraded(
            runlog=runlog,
            run_id=run_id,
            safe_data_fn=safe_data_fn,
            audit_fn=audit_fn,
            action="write_shared_last_run",
            exc=exc,
            extra={"reason": reason, **({"error_code": error_code} if error_code else {})},
        )
    run_markets = {
        str(market).strip().upper()
        for field in ("markets_to_run", "scheduler_markets")
        for market in (tick_metrics.get(field) or [])
    }
    for result in results:
        account = str(result.account)
        payload = account_payloads.get(account, {})
        if account in (tick_metrics.get("scan_outcomes") or {}):
            payload["scan_ok"] = tick_metrics["scan_outcomes"][account]
        if (
            account not in failed_accounts
            and (
                error_code == "SCAN_FAILED"
                or (bool(watchdog_blocked) and error_code == watchdog_error_code)
            )
        ):
            payload.pop("error_code", None)
        if len(run_markets) == 1 and run_markets <= {"US", "HK"}:
            payload["market"] = next(iter(run_markets))
        try:
            state_repo.write_account_last_run(base, result.account, payload)
            state_repo.write_run_account_last_run(base, run_id, result.account, payload)
            audit_fn("write", "write_account_last_run", run_id=run_id, account=account, status=audit_status, message=reason)
        except Exception as exc:
            _record_finalize_degraded(
                runlog=runlog,
                run_id=run_id,
                safe_data_fn=safe_data_fn,
                audit_fn=audit_fn,
                action="write_account_last_run",
                exc=exc,
                account=account,
                extra={"reason": reason, **({"error_code": error_code} if error_code else {})},
            )
    metrics_action = "write_tick_metrics"
    try:
        tick_metrics["sent"] = False
        tick_metrics["reason"] = reason
        if error_code:
            tick_metrics["error_code"] = str(error_code)
        state_repo.write_tick_metrics(base, run_id, tick_metrics)
        metrics_action = "append_tick_metrics_history"
        state_repo.append_tick_metrics_history(base, run_id, tick_metrics)
        metrics_action = "write_tick_metrics"
        audit_fn("write", "write_tick_metrics", run_id=run_id, status=audit_status, message=reason)
    except Exception as exc:
        _record_finalize_degraded(
            runlog=runlog,
            run_id=run_id,
            safe_data_fn=safe_data_fn,
            audit_fn=audit_fn,
            action=metrics_action,
            exc=exc,
            extra={"reason": reason, **({"error_code": error_code} if error_code else {})},
        )

    run_end_kwargs: dict[str, Any] = {
        "data": safe_data_fn(
            build_run_end_payload(
                no_send=no_send,
                results=results,
                sent_accounts=[],
                reason=reason,
            )
        )
    }
    if error_code:
        run_end_kwargs["error_code"] = error_code
    run_end_kwargs["data"]["failed_scan_accounts"] = failed_accounts
    if watchdog_blocked:
        run_end_kwargs["data"]["watchdog_blocked_accounts"] = watchdog_blocked
    runlog.safe_event("run_end", outcome, **run_end_kwargs)
    if outcome != "error":
        on_success()
    return int(return_code)


def finalize_multi_tick_run(
    *,
    base,
    run_id: str,
    runlog,
    results: list[Any],
    tick_metrics: dict[str, Any],
    no_send: bool,
    sent_accounts: list[str],
    notify_failures: list[dict[str, object]],
    notify_summary: dict[str, int],
    channel: str | None,
    target: str | None,
    state_repo,
    read_json_fn: Callable[..., dict[str, Any]],
    shared_state_dir_getter: Callable[[Any], Any],
    utc_now_fn: Callable[[], str],
    audit_fn: Callable[..., Any],
    safe_data_fn: Callable[[dict[str, Any]], dict[str, Any]],
    on_success: Callable[[], Any],
) -> int:
    failed_accounts = failed_scan_accounts(tick_metrics)
    watchdog_blocked = _watchdog_blocked_accounts(tick_metrics)
    watchdog_error_code = _primary_watchdog_blocked_error_code(tick_metrics)
    non_watchdog_scan_failures = [
        account for account in failed_accounts if account not in watchdog_blocked
    ]
    try:
        last_run_path = (shared_state_dir_getter(base) / "last_run.json").resolve()
        prev = read_json_fn(last_run_path, {})
        run_meta = build_shared_last_run_meta(
            run_id=run_id,
            now_utc=utc_now_fn(),
            channel=channel,
            target=target,
            results=results,
            sent_accounts=sent_accounts,
            notify_failures=notify_failures,
            notify_summary=notify_summary,
            no_send=no_send,
        )
        run_meta["scan_outcomes"] = dict(tick_metrics.get("scan_outcomes") or {})
        state_repo.write_shared_last_run(
            base,
            build_shared_last_run_payload(prev_payload=prev, run_meta=run_meta, history_limit=20),
        )
        audit_fn("write", "write_shared_last_run", run_id=run_id, extra={"sent_accounts": list(sent_accounts)})
    except Exception as exc:
        _record_finalize_degraded(
            runlog=runlog,
            run_id=run_id,
            safe_data_fn=safe_data_fn,
            audit_fn=audit_fn,
            action="write_shared_last_run",
            exc=exc,
            extra={"sent_accounts": list(sent_accounts)},
        )

    if notify_failures or failed_accounts or watchdog_blocked:
        run_end_error_code = (
            "SCAN_FAILED"
            if non_watchdog_scan_failures
            else watchdog_error_code or "SCAN_FAILED"
            if (failed_accounts or watchdog_blocked)
            else "NOTIFY_PARTIAL_FAILED"
            if sent_accounts
            else "NOTIFY_FAILED"
        )
        runlog.safe_event(
            "run_end",
            "error",
            error_code=run_end_error_code,
            data=safe_data_fn({
                "failed_scan_accounts": failed_accounts,
                **({"watchdog_blocked_accounts": watchdog_blocked} if watchdog_blocked else {}),
                **build_run_end_payload(
                    no_send=no_send,
                    results=results,
                    sent_accounts=sent_accounts,
                    notify_failures=notify_failures,
                    notify_summary=notify_summary,
                ),
            }),
        )
        return 2 if watchdog_blocked else 1

    runlog.safe_event(
        "run_end",
        "ok",
        data=safe_data_fn(
            build_run_end_payload(
                no_send=no_send,
                results=results,
                sent_accounts=sent_accounts,
                notify_summary=notify_summary,
            )
        ),
    )
    on_success()
    return 0
