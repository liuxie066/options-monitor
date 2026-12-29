from __future__ import annotations

import atexit
import faulthandler
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from domain.domain.incidents import (
    normalize_timestamp_to_utc,
    sanitize_account,
    sanitize_error_code,
    sanitize_stage,
)
from domain.storage.repositories import state_repo
from src.application.account_config import accounts_from_config_path
from src.application.multi_tick.opend_guard import read_opend_phone_verify_pending_state
from src.application.runtime_config_freshness import (
    RuntimeConfigFreshnessError,
    RuntimeConfigIdentityError,
    ensure_runtime_config_freshness,
    ensure_runtime_config_identity,
)
from src.application.runtime_paths import resolve_runtime_root
from src.application.runtime_trigger_context import resolve_tick_deadline, tick_subprocess_env
from src.application.symbol_mutations import split_symbol_whitelist
from src.application.system_alerts import report_system_failure, report_system_recovery
from src.infrastructure.io_utils import atomic_write_json, read_json
from src.infrastructure.run_log import create_run_id


@dataclass(frozen=True)
class TickCronPlan:
    market: str
    config_path: str
    accounts: list[str]
    symbols: list[str]
    timeout_seconds: int
    lock_path: str
    trigger_env: dict[str, str]
    tick_argv: list[str]


_MARKET_DEFAULTS = {
    "hk": {
        "config_path": "config.hk.json",
        "lock_path": "/tmp/om-tick-hk.lock",
        "trigger_job_id": "om-tick-hk",
        "trigger_job_name": "options-monitor hk tick",
        "trigger_timezone": "Asia/Hong_Kong",
    },
    "us": {
        "config_path": "config.us.json",
        "lock_path": "/tmp/om-tick-us.lock",
        "trigger_job_id": "om-tick-us",
        "trigger_job_name": "options-monitor us tick",
        "trigger_timezone": "America/New_York",
    },
}




def _normalize_market(market: str) -> str:
    out = str(market or "").strip().lower()
    if out not in _MARKET_DEFAULTS:
        raise ValueError(f"unsupported tick-cron market: {market}")
    return out


def _normalize_accounts(accounts: list[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    for item in accounts or []:
        account = str(item or "").strip()
        if account:
            out.append(account)
    return out


def _normalize_symbols(symbols: list[str] | tuple[str, ...] | None) -> list[str]:
    if symbols:
        split_symbol_whitelist(",".join(str(item or "") for item in symbols))
    out: list[str] = []
    for item in symbols or []:
        symbol = str(item or "").strip()
        if symbol:
            out.append(symbol)
    return out


def _normalize_timeout(timeout_seconds: int | str | None) -> int:
    try:
        out = int(timeout_seconds or 600)
    except (TypeError, ValueError):
        out = 600
    return max(1, out)


def build_tick_cron_plan(
    *,
    market: str,
    accounts: list[str] | tuple[str, ...] | None = None,
    symbols: list[str] | tuple[str, ...] | None = None,
    timeout_seconds: int | str | None = 600,
    config_path: str | None = None,
    lock_path: str | None = None,
    trigger_job_id: str | None = None,
    trigger_job_name: str | None = None,
    trigger_schedule: str | None = None,
    no_send: bool = False,
    force: bool = False,
    debug: bool = False,
    allow_stale_config: bool = False,
) -> TickCronPlan:
    market_key = _normalize_market(market)
    defaults = _MARKET_DEFAULTS[market_key]
    account_values = _normalize_accounts(accounts)
    symbol_values = _normalize_symbols(symbols)
    timeout_value = _normalize_timeout(timeout_seconds)
    resolved_config = str(config_path or defaults["config_path"])
    resolved_lock = str(lock_path or defaults["lock_path"])
    no_send = bool(no_send or symbol_values)

    tick_argv = [
        "./om",
        "run",
        "tick",
        "--config",
        resolved_config,
        "--market-config",
        market_key,
    ]
    if account_values:
        tick_argv.extend(["--accounts", *account_values])
    if symbol_values:
        tick_argv.extend(["--symbols", ",".join(symbol_values)])
    if no_send:
        tick_argv.append("--no-send")
    if force:
        tick_argv.append("--force")
    if debug:
        tick_argv.append("--debug")
    if allow_stale_config:
        tick_argv.append("--allow-stale-config")

    trigger_env = {
        "OM_TRIGGER_SOURCE": "diagnostic" if symbol_values else "cron",
        "OM_TRIGGER_JOB_ID": str(trigger_job_id or defaults["trigger_job_id"]),
        "OM_TRIGGER_JOB_NAME": str(trigger_job_name or defaults["trigger_job_name"]),
        "OM_TRIGGER_TIMEZONE": str(defaults["trigger_timezone"]),
        "OM_TIMEOUT_SECONDS": str(timeout_value),
    }
    schedule = str(trigger_schedule or "").strip()
    if schedule:
        trigger_env["OM_TRIGGER_SCHEDULE"] = schedule

    return TickCronPlan(
        market=market_key,
        config_path=resolved_config,
        accounts=account_values,
        symbols=symbol_values,
        timeout_seconds=timeout_value,
        lock_path=resolved_lock,
        trigger_env=trigger_env,
        tick_argv=tick_argv,
    )


def _write_line(stream: Any, text: str) -> None:
    try:
        stream.write(text + "\n")
        stream.flush()
    except Exception:
        pass


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return normalize_timestamp_to_utc(value)


def _resolve_tick_episode_started_at(
    *,
    base: Path,
    market: str,
    accounts: list[str],
    code: str,
    stage: str,
    now_iso: str,
) -> str:
    """Compute a stable episode_started_at for tick_cron failure snapshots.

    Preserves the prior episode_started_at across pure retries of the same active failure,
    and advances to now_iso on ok/missing -> failed transitions, identity changes
    (error_code/stage/accounts), or when system_alerts recorded a strictly newer recovery
    for the uncovered effective account scope (matching src/application/incidents.py).
    """
    current_path = (
        base / "output_shared" / "state" / "current" / f"tick_cron_last_result.{market}.current.json"
    )
    prev = read_json(current_path, {})
    if not isinstance(prev, dict):
        return now_iso
    prev_status = str(prev.get("status") or "").strip().lower()
    if prev_status not in {"failed", "evidence_incomplete"}:
        return now_iso
    prev_code = sanitize_error_code(prev.get("error_code"), fallback="TICK_EXEC_FAILED")
    cur_code = sanitize_error_code(code, fallback="TICK_EXEC_FAILED")
    prev_stage = sanitize_stage(prev.get("stage"))
    cur_stage = sanitize_stage(stage)
    prev_accounts_raw = prev.get("accounts")
    prev_accounts = (
        sorted({acc for item in prev_accounts_raw if (acc := sanitize_account(item)) is not None})
        if isinstance(prev_accounts_raw, list)
        else []
    )
    cur_accounts = sorted({acc for item in accounts if (acc := sanitize_account(item)) is not None})
    if (prev_code, prev_stage, prev_accounts) != (cur_code, cur_stage, cur_accounts):
        return now_iso

    prev_event_dt = _parse_iso_utc(prev.get("event_at_utc"))
    raw_episode_started = prev.get("episode_started_at")
    if isinstance(raw_episode_started, str) and raw_episode_started.strip():
        prev_started_dt = _parse_iso_utc(raw_episode_started)
        if prev_started_dt is None:
            return now_iso
        preserved_started_iso = raw_episode_started.strip()
        # Always judge whether a NEW recovery happened strictly after the previous failure
        # observation (prev_event_dt), never against an earlier day-anchored episode_started_at.
        recovery_check_dt = prev_event_dt if prev_event_dt is not None else prev_started_dt
    else:
        # Upgrade compatibility for legacy snapshots lacking episode_started_at:
        # preserve the legacy reader's utc_day_start anchor across pure retries so upgrading
        # does not trigger a one-time duplicate replay, while still checking recovery against
        # prev event_at_utc.
        if prev_event_dt is None:
            return now_iso
        preserved_started_iso = prev_event_dt.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        recovery_check_dt = prev_event_dt

    alerts = read_json(base / "output_shared" / "state" / "system_alerts.json", {})
    if isinstance(alerts, dict):
        # Mirror src/application/incidents.py: collect active S1 tick coverage for this
        # (market, code, stage) and subtract covered accounts before checking recoveries.
        active_covered_accounts: set[str | None] = set()
        recovered_rows: list[tuple[str | None, datetime]] = []
        for row in alerts.values():
            if not isinstance(row, dict):
                continue
            row_status = str(row.get("status") or "").strip().lower()
            if row_status not in {"failed", "recovered", "retired"}:
                continue
            row_unit = str(row.get("unit") or "").strip().lower()
            if "tick" not in row_unit:
                continue
            if str(row.get("market") or "").strip().lower() != market:
                continue
            row_code = sanitize_error_code(row.get("failure_code"), fallback="RUNTIME_FAULT")
            if row_code != cur_code:
                continue
            row_stage = sanitize_stage(row.get("stage"))
            if row_stage != cur_stage:
                continue
            if row_stage in {"delivery", "receipt_delivery", "recovery_delivery"}:
                continue
            row_acc_norm = sanitize_account(row.get("account"))
            if row_status == "failed":
                active_covered_accounts.add(row_acc_norm)
            else:
                resolved_dt = _parse_iso_utc(row.get("recovered_at")) or _parse_iso_utc(row.get("retired_at"))
                if resolved_dt is not None:
                    recovered_rows.append((row_acc_norm, resolved_dt))

        if None not in active_covered_accounts:
            if cur_accounts:
                uncovered = [acc for acc in cur_accounts if acc not in active_covered_accounts]
                if uncovered:
                    target_accounts: set[str | None] = {None, *uncovered}
                    for row_acc_norm, resolved_dt in recovered_rows:
                        if row_acc_norm in target_accounts and resolved_dt > recovery_check_dt:
                            return now_iso
            else:
                for row_acc_norm, resolved_dt in recovered_rows:
                    if row_acc_norm is None and resolved_dt > recovery_check_dt:
                        return now_iso

    return preserved_started_iso


def _resolve_opend_login_state_for_accounts(base: Path, accounts: list[str] | None) -> str:
    pending_state = read_opend_phone_verify_pending_state(base)
    if not pending_state.get("pending"):
        return "unknown"
    entries = pending_state.get("entries")
    valid_entries = (
        [value for value in entries.values() if isinstance(value, dict)]
        if isinstance(entries, dict)
        else []
    )
    is_global = bool(pending_state.get("global_pending")) or not valid_entries or any(
        str(entry.get("capability") or "").strip().lower() != "broker"
        for entry in valid_entries
    )
    if is_global:
        return "phone_verify_pending"
    pending_accounts: set[str] = set()
    has_unowned = False
    for entry in valid_entries:
        raw_accounts = entry.get("accounts")
        entry_accounts = (
            {str(item).strip().lower() for item in raw_accounts if str(item or "").strip()}
            if isinstance(raw_accounts, list)
            else set()
        )
        if not entry_accounts:
            has_unowned = True
        pending_accounts.update(entry_accounts)
    if has_unowned:
        return "phone_verify_pending"
    target_accounts = {
        str(acct).strip().lower()
        for acct in (accounts or [])
        if str(acct or "").strip() and str(acct or "").strip() != "-"
    }
    return "phone_verify_pending" if bool(target_accounts & pending_accounts) else "unknown"


def _record_failure(
    *,
    base: Path,
    run_id: str,
    plan: TickCronPlan,
    code: str,
    stage: str,
    rc: int,
    message: str,
    stderr: Any,
    cwd: str | Path | None,
    failed_accounts: list[str] | None = None,
    notified_accounts: list[str] | None = None,
) -> None:
    accounts = plan.accounts if failed_accounts is None else failed_accounts
    now = datetime.now(timezone.utc).isoformat()
    login_state = _resolve_opend_login_state_for_accounts(base, accounts)
    event = state_repo.normalize_audit_event({
        "event_type": "tick_cron",
        "action": "failed",
        "status": "error",
        "run_id": run_id,
        "error_code": code,
        "message": message[:500],
        "event_at_utc": now,
        "extra": {
            "market": plan.market,
            "accounts": accounts,
            "account": accounts[0] if len(accounts) == 1 else None,
            "failure_code": code,
            "stage": stage,
            "trigger_source": plan.trigger_env["OM_TRIGGER_SOURCE"],
            "rc": rc,
            "first_error_at": now,
            "opend_login_state": login_state,
            "failure_notification_confirmed_accounts": list(notified_accounts or []),
        },
    })
    incomplete: list[str] = []
    try:
        state_repo.append_run_audit_jsonl(base, run_id, "audit_events.jsonl", event)
    except Exception:
        incomplete.append("run")
    try:
        state_repo.append_shared_audit_jsonl(base, "audit_events.jsonl", event)
    except Exception:
        incomplete.append("shared")
    try:
        episode_started_at = _resolve_tick_episode_started_at(
            base=base,
            market=plan.market,
            accounts=accounts,
            code=code,
            stage=stage,
            now_iso=now,
        )
        state_repo.write_shared_current_read_model(
            base,
            f"tick_cron_last_result.{plan.market}.current.json",
            {"status": "evidence_incomplete" if incomplete else "failed", "run_id": run_id,
             "market": plan.market, "accounts": accounts, "error_code": code,
             "stage": stage, "rc": rc, "event_at_utc": now,
             "episode_started_at": episode_started_at, "incomplete": incomplete},
        )
    except Exception:
        incomplete.append("latest")
    if incomplete:
        _write_line(stderr, "<3>FAILURE_RECORD_WRITE_FAILED stages=" + ",".join(incomplete))
    if "--no-send" in plan.tick_argv:
        return
    config = read_json(_resolve_config_for_preflight(plan, cwd=cwd), {})
    if isinstance(config, dict):
        for account in accounts or ["-"]:
            if account in (notified_accounts or []):
                continue
            acct_login_state = _resolve_opend_login_state_for_accounts(
                base,
                [account] if account != "-" else accounts,
            )
            try:
                report_system_failure(
                    base=base, config=config, unit=f"options-monitor-tick-{plan.market}.service",
                    market=plan.market, account=account, failure_code=code, stage=stage,
                    run_id=run_id, rc=rc, first_error_at=now, opend_login_state=acct_login_state,
                )
            except Exception as exc:
                _write_line(stderr, f"<3>ALERT_RECORD_FAILED {type(exc).__name__}")


def _effective_plan_accounts(plan: TickCronPlan, *, cwd: str | Path | None) -> list[str]:
    if plan.accounts:
        return list(plan.accounts)
    try:
        configured = accounts_from_config_path(_resolve_config_for_preflight(plan, cwd=cwd), fallback=())
    except Exception:
        return []
    return [str(account).strip() for account in configured if str(account).strip()]


def _receipt_row_failed(row: dict[str, Any]) -> bool:
    return (
        row.get("scan_ok") is False
        or row.get("notify_failed") is True
        or row.get("notify_ambiguous") is True
    )


def _completed_receipt(
    base: Path,
    run_id: str,
    plan: TickCronPlan,
    *,
    rc: int = 0,
    expected_accounts: list[str] | None = None,
) -> dict[str, Any] | None:
    path = base / "output_runs" / run_id / "state" / "child_tick_completion.json"
    target_accounts = list(plan.accounts) if expected_accounts is None else list(expected_accounts)
    try:
        receipt = read_json(path, {})
        if not isinstance(receipt, dict):
            return None
        accounts = receipt.get("accounts")
        if (receipt.get("status") != ("ok" if rc == 0 else "failed")
            or receipt.get("wrapper_run_id") != run_id or receipt.get("market") != plan.market
            or not isinstance(accounts, list) or any(not isinstance(a, str) for a in accounts)
            or len(accounts) != len(set(accounts)) or sorted(accounts) != sorted(target_accounts)
            or not isinstance(receipt.get("inner_run_id"), str) or not receipt["inner_run_id"].strip()
            or Path(receipt["inner_run_id"]).name != receipt["inner_run_id"]
            or receipt["inner_run_id"] in {".", ".."} or "\\" in receipt["inner_run_id"]):
            return None
        if "rc" in receipt and (type(receipt["rc"]) is not int or receipt["rc"] != rc):
            return None
        outcomes = receipt.get("account_outcomes")
        if outcomes is None:
            return receipt if rc == 0 else None  # Existing success receipts remain readable.
        if type(receipt.get("rc")) is not int or receipt["rc"] != rc or not isinstance(outcomes, list):
            return None
        if len(outcomes) != len(accounts) or any(not isinstance(row, dict) for row in outcomes):
            return None
        if sorted(row.get("account", "") for row in outcomes) != sorted(accounts):
            return None
        for row in outcomes:
            if any(type(row.get(key)) is not bool for key in ("notify_failed", "failure_notification_confirmed")):
                return None
            if "notify_ambiguous" in row and type(row.get("notify_ambiguous")) is not bool:
                return None
            scan_ok = row.get("scan_ok")
            scan_status = row.get("scan_status")
            if scan_status is None:
                if type(scan_ok) is not bool:
                    return None
            elif scan_status == "skipped":
                if scan_ok is not None or rc == 0:
                    return None
            elif scan_status == "scanned_ok":
                if scan_ok is not True:
                    return None
            elif scan_status == "failed":
                if scan_ok is not False:
                    return None
            else:
                return None
            if row["failure_notification_confirmed"] and (
                scan_ok is not False or row["notify_failed"] or row.get("notify_ambiguous") is True
            ):
                return None
            if rc == 0 and scan_ok is not True:
                return None
        has_failure = any(_receipt_row_failed(row) for row in outcomes)
        if has_failure != (rc != 0):
            return None
        return receipt
    except (OSError, ValueError, TypeError):
        return None


def _full_account_scope(
    plan: TickCronPlan,
    *,
    cwd: str | Path | None,
    effective_accounts: list[str] | None = None,
) -> bool:
    try:
        configured = accounts_from_config_path(_resolve_config_for_preflight(plan, cwd=cwd), fallback=())
    except Exception:
        return False
    target = list(plan.accounts) if effective_accounts is None else list(effective_accounts)
    return bool(configured) and len(target) == len(configured) and set(target) == set(configured)




def _resolve_config_for_preflight(plan: TickCronPlan, *, cwd: str | Path | None) -> Path:
    config_path = Path(plan.config_path).expanduser()
    if config_path.is_absolute():
        return config_path.resolve()
    base = Path(cwd).expanduser() if cwd is not None else Path.cwd()
    return (base / config_path).resolve()


def _preflight_runtime_config(
    *,
    plan: TickCronPlan,
    cwd: str | Path | None,
    allow_stale_config: bool,
) -> dict[str, Any] | None:
    if allow_stale_config:
        return None
    config_path = _resolve_config_for_preflight(plan, cwd=cwd)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"[CONFIG_ERROR] failed to read runtime config for preflight: {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit(f"[CONFIG_ERROR] runtime config must be a JSON object: {config_path}")
    repo_root = Path(__file__).resolve().parents[2]
    try:
        ensure_runtime_config_identity(
            raw,
            explicit_market=plan.market,
            runtime_config_path=config_path,
        )
        return ensure_runtime_config_freshness(
            raw,
            repo_root=repo_root,
            market=plan.market,
            runtime_config_path=config_path,
        )
    except RuntimeConfigIdentityError as exc:
        raise SystemExit(str(exc)) from exc
    except RuntimeConfigFreshnessError as exc:
        raise SystemExit(str(exc)) from exc


def _observation_clock() -> float | None:
    try:
        return time.monotonic()
    except Exception:
        return None


@contextmanager
def _observe_cron_phase(timings: dict[str, Any], name: str):
    started = _observation_clock()
    try:
        yield
    finally:
        ended = _observation_clock()
        timings[name] = max(0.0, ended - started) if started is not None and ended is not None else None
        deadline = timings.get("_deadline")
        timings[name.removesuffix("_seconds") + "_deadline_remaining_seconds"] = deadline - ended if deadline is not None and ended is not None else None


def _save_cron_observation(timings: dict[str, Any]) -> None:
    try:
        target = timings.get("_target")
        if target is not None:
            atomic_write_json(target, {k: v for k, v in timings.items() if not k.startswith("_")})
    except Exception:
        # Observations must not change the wrapper's result or exception.
        pass


@contextmanager
def _observe_tick_cron():
    started = _observation_clock()
    timings: dict[str, Any] = {"terminal_status": "running"}
    try:
        timings["started_at_utc"] = datetime.now(timezone.utc).isoformat()
    except Exception:
        timings["started_at_utc"] = None
    try:
        yield timings
    except BaseException as exc:
        timings["terminal_status"] = "cancelled" if isinstance(exc, KeyboardInterrupt) else "error"
        timings.pop("return_code", None)
        raise
    finally:
        ended = _observation_clock()
        timings["outer_elapsed_seconds"] = max(0.0, ended - started) if started is not None and ended is not None else None
        deadline = timings.get("_deadline")
        timings["deadline_remaining_seconds"] = deadline - ended if deadline is not None and ended is not None else None
        try:
            timings["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        except Exception:
            timings["finished_at_utc"] = None
        timings["observation_complete"] = True
        _save_cron_observation(timings)


def _child_tick_command(
    plan: TickCronPlan,
    *,
    base: Path,
    propagate_runtime_root_arg: bool,
    inherit_no_local_env_file: bool,
) -> list[str]:
    command = list(plan.tick_argv)
    extra: list[str] = []
    if propagate_runtime_root_arg and "--runtime-root" not in command:
        extra.extend(["--runtime-root", str(base)])
    if inherit_no_local_env_file and "--no-local-env-file" not in command:
        extra.append("--no-local-env-file")
    if not extra:
        return command
    # Insert right after ["./om", "run", "tick"] so trailing flags (such as --allow-stale-config) keep their position.
    insert_at = 3 if command[:3] == ["./om", "run", "tick"] else len(command)
    return [*command[:insert_at], *extra, *command[insert_at:]]


def _tick_cron_structured_result(
    *,
    plan: TickCronPlan,
    rc: int,
    status: str,
    wrapper_run_id: str | None = None,
    runtime_root: Path | None = None,
    receipt: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    child_command: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "rc": int(rc),
        "status": status,
        "market": plan.market,
        "config_path": plan.config_path,
        "accounts": list(plan.accounts),
        "symbols": list(plan.symbols),
        "no_send": "--no-send" in plan.tick_argv,
        "timeout_seconds": plan.timeout_seconds,
        "lock_path": plan.lock_path,
        "trigger_env": dict(plan.trigger_env),
        "command": list(child_command if child_command is not None else plan.tick_argv),
        "wrapper_run_id": wrapper_run_id,
        "runtime_root": str(runtime_root) if runtime_root is not None else None,
        "receipt": receipt,
        "error_code": error_code,
        "error_message": error_message,
    }


def run_tick_cron(
    *,
    market: str,
    accounts: list[str] | tuple[str, ...] | None = None,
    symbols: list[str] | tuple[str, ...] | None = None,
    timeout_seconds: int | str | None = 600,
    config_path: str | None = None,
    lock_path: str | None = None,
    trigger_job_id: str | None = None,
    trigger_job_name: str | None = None,
    trigger_schedule: str | None = None,
    no_send: bool = False,
    force: bool = False,
    debug: bool = False,
    allow_stale_config: bool = False,
    cwd: str | Path | None = None,
    dry_run_command: bool = False,
    run_cmd: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    preflight_config_fn: Callable[..., Any] | None = _preflight_runtime_config,
    stdout: Any = None,
    stderr: Any = None,
    environ: dict[str, str] | None = None,
    runtime_root: str | Path | None = None,
    return_result: bool = False,
    redirect_child_stdout_to_stderr: bool = False,
    propagate_runtime_root_arg: bool = False,
    inherit_no_local_env_file: bool = False,
) -> int | dict[str, Any]:
    with _observe_tick_cron() as observation:
        plan = build_tick_cron_plan(
            market=market,
            accounts=accounts,
            symbols=symbols,
            timeout_seconds=timeout_seconds,
            config_path=config_path,
            lock_path=lock_path,
            trigger_job_id=trigger_job_id,
            trigger_job_name=trigger_job_name,
            trigger_schedule=trigger_schedule,
            no_send=no_send,
            force=force,
            debug=debug,
            allow_stale_config=allow_stale_config,
        )
        if dry_run_command:
            plan_payload = {
                "market": plan.market,
                "config_path": plan.config_path,
                "accounts": plan.accounts,
                "symbols": plan.symbols,
                "timeout_seconds": plan.timeout_seconds,
                "lock_path": plan.lock_path,
                "trigger_env": dict(plan.trigger_env),
                "command": list(plan.tick_argv),
            }
            if return_result:
                return _tick_cron_structured_result(
                    plan=plan,
                    rc=0,
                    status="dry_run_plan",
                    child_command=list(plan.tick_argv),
                )
            return plan_payload
        if stdout is None:
            stdout = sys.stdout
        if stderr is None:
            stderr = sys.stderr

        lock_file = Path(plan.lock_path)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        with lock_file.open("a+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not return_result:
                    _write_line(stdout, "SKIP_LOCKED")
                    return 0
                _write_line(stderr, "SKIP_LOCKED")
                return _tick_cron_structured_result(
                    plan=plan,
                    rc=0,
                    status="skipped_locked",
                )

            env = dict(environ if environ is not None else os.environ)
            base = resolve_runtime_root(
                repo_root=Path(cwd).resolve() if cwd is not None else Path.cwd(),
                runtime_root=runtime_root,
                environ=env,
                user_home=Path.home() if environ is None else None,
            ).runtime_root
            run_id = create_run_id()
            observation.update(
                _target=base / "output_runs" / run_id / "state" / "tick_process_timings.json",
                wrapper_run_id=run_id, market=plan.market, accounts=list(plan.accounts),
            )
            env.update(plan.trigger_env)
            env["OM_RUNTIME_ROOT"] = str(base)
            deadline = resolve_tick_deadline(timeout_seconds=plan.timeout_seconds, environ=env)
            observation["_deadline"] = deadline
            budget_at = _observation_clock()
            observation["deadline_budget_seconds"] = deadline - budget_at if budget_at is not None else None
            env = tick_subprocess_env(deadline=deadline, environ=env)
            env["OM_TICK_CRON_RUN_ID"] = run_id
            trace_path = base / "output_runs" / run_id / "state" / "tick_hang_traceback.txt"
            env["OM_TICK_HANG_TRACEBACK_PATH"] = str(trace_path)
            child_command = _child_tick_command(
                plan,
                base=base,
                propagate_runtime_root_arg=bool(propagate_runtime_root_arg or run_cmd is None),
                inherit_no_local_env_file=bool(inherit_no_local_env_file),
            )

            if preflight_config_fn is not None:
                try:
                    with _observe_cron_phase(observation, "preflight_seconds"):
                        preflight_config_fn(
                            plan=plan,
                            cwd=cwd,
                            allow_stale_config=allow_stale_config,
                        )
                except Exception as exc:
                    observation.update(terminal_status="preflight_failed", return_code=1)
                    _record_failure(base=base, run_id=run_id, plan=plan,
                                    code="TICK_PREFLIGHT_FAILED", stage="preflight", rc=1,
                                    message=f"{type(exc).__name__}: {exc}", stderr=stderr, cwd=cwd)
                    _write_line(stderr, "<3>EXEC_PREFLIGHT_FAILED_RC_1")
                    if return_result:
                        return _tick_cron_structured_result(
                            plan=plan,
                            rc=1,
                            status="preflight_failed",
                            wrapper_run_id=run_id,
                            runtime_root=base,
                            error_code="TICK_PREFLIGHT_FAILED",
                            error_message=f"{type(exc).__name__}: {exc}",
                            child_command=child_command,
                        )
                    return 1
                except SystemExit as exc:
                    observation.update(terminal_status="preflight_failed", return_code=1)
                    _record_failure(base=base, run_id=run_id, plan=plan,
                                    code="TICK_PREFLIGHT_FAILED", stage="preflight", rc=1,
                                    message=str(exc), stderr=stderr, cwd=cwd)
                    _write_line(stderr, "<3>" + str(exc))
                    if return_result:
                        return _tick_cron_structured_result(
                            plan=plan,
                            rc=1,
                            status="preflight_failed",
                            wrapper_run_id=run_id,
                            runtime_root=base,
                            error_code="TICK_PREFLIGHT_FAILED",
                            error_message=str(exc),
                            child_command=child_command,
                        )
                    return 1

            process_timings = observation
            try:
                with _observe_cron_phase(observation, "child_elapsed_seconds"):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(child_command, plan.timeout_seconds)
                    if run_cmd is None:
                        proc = _run_tick_process_group(
                            command=child_command,
                            cwd=cwd,
                            env=env,
                            timeout_seconds=plan.timeout_seconds,
                            timings=process_timings,
                            redirect_stdout_to_stderr=bool(redirect_child_stdout_to_stderr),
                            stderr_stream=stderr,
                        )
                    else:
                        proc = run_cmd(
                            child_command,
                            cwd=str(cwd) if cwd is not None else None,
                            env=env,
                            timeout=remaining,
                            check=False,
                        )
                        if redirect_child_stdout_to_stderr:
                            captured_out = getattr(proc, "stdout", None)
                            if captured_out:
                                text = (
                                    captured_out.decode("utf-8", errors="replace")
                                    if isinstance(captured_out, (bytes, bytearray))
                                    else str(captured_out)
                                )
                                if text:
                                    stderr.write(text)
                                    stderr.flush()
            except subprocess.TimeoutExpired:
                observation.update(terminal_status="timeout", return_code=124)
                _record_failure(base=base, run_id=run_id, plan=plan,
                                code="TICK_TIMEOUT", stage="timeout", rc=124,
                                message="tick child timed out", stderr=stderr, cwd=cwd)
                _write_line(stderr, "<3>EXEC_TIMEOUT_RC_124")
                if return_result:
                    return _tick_cron_structured_result(
                        plan=plan,
                        rc=124,
                        status="timeout",
                        wrapper_run_id=run_id,
                        runtime_root=base,
                        error_code="TICK_TIMEOUT",
                        error_message="tick child timed out",
                        child_command=child_command,
                    )
                return 124
            except Exception as exc:
                observation.update(terminal_status="start_failed", return_code=1)
                _record_failure(base=base, run_id=run_id, plan=plan,
                                code="TICK_START_FAILED", stage="start", rc=1,
                                message=f"{type(exc).__name__}: {exc}", stderr=stderr, cwd=cwd)
                _write_line(stderr, "<3>EXEC_START_FAILED_RC_1")
                if return_result:
                    return _tick_cron_structured_result(
                        plan=plan,
                        rc=1,
                        status="start_failed",
                        wrapper_run_id=run_id,
                        runtime_root=base,
                        error_code="TICK_START_FAILED",
                        error_message=f"{type(exc).__name__}: {exc}",
                        child_command=child_command,
                    )
                return 1
            finally:
                # Keep a partial checkpoint if wrapper post-processing never finishes.
                _save_cron_observation(observation)
            with _observe_cron_phase(observation, "postprocess_seconds"):
                rc = int(getattr(proc, "returncode", 1))
                effective_accounts = _effective_plan_accounts(plan, cwd=cwd)
                receipt = _completed_receipt(
                    base, run_id, plan, rc=rc, expected_accounts=effective_accounts,
                )
                if rc != 0:
                    outcomes = receipt.get("account_outcomes") if receipt else None
                    failed_accounts = (
                        [row["account"] for row in outcomes if _receipt_row_failed(row)]
                        if outcomes
                        else (effective_accounts if effective_accounts else None)
                    )
                    notified_accounts = (
                        [row["account"] for row in outcomes if row["failure_notification_confirmed"]]
                        if outcomes
                        else None
                    )
                    _record_failure(base=base, run_id=run_id, plan=plan,
                                    code="TICK_EXEC_FAILED", stage="child_exit", rc=rc,
                                    message=f"tick child exited with rc={rc}", stderr=stderr, cwd=cwd,
                                    failed_accounts=failed_accounts, notified_accounts=notified_accounts)
                    _write_line(stderr, f"<3>EXEC_FAILED_RC_{rc}")
                elif (
                    _full_account_scope(plan, cwd=cwd, effective_accounts=effective_accounts)
                    and not plan.symbols
                    and not no_send
                    and not force
                    and receipt is not None
                ):
                    config = read_json(_resolve_config_for_preflight(plan, cwd=cwd), {})
                    if isinstance(config, dict):
                        for account in effective_accounts or ["-"]:
                            for code, stage in (("TICK_PREFLIGHT_FAILED", "preflight"),
                                                ("TICK_TIMEOUT", "timeout"),
                                                ("TICK_START_FAILED", "start"),
                                                ("TICK_EXEC_FAILED", "child_exit")):
                                try:
                                    report_system_recovery(
                                        base=base, config=config, unit=f"options-monitor-tick-{plan.market}.service",
                                        market=plan.market, account=account, failure_code=code, stage=stage,
                                    )
                                except Exception as exc:
                                    _write_line(stderr, f"<3>ALERT_RECOVERY_RECORD_FAILED {type(exc).__name__}")
                    try:
                        state_repo.write_shared_current_read_model(
                            base, f"tick_cron_last_result.{plan.market}.current.json",
                            {"status": "ok", "run_id": run_id, "market": plan.market,
                             "accounts": effective_accounts, "event_at_utc": datetime.now(timezone.utc).isoformat()},
                        )
                    except Exception:
                        _write_line(stderr, "<3>FAILURE_RECORD_WRITE_FAILED stages=latest_success")
                        observation.update(terminal_status="finalization_failed", return_code=1)
                        if return_result:
                            return _tick_cron_structured_result(
                                plan=plan,
                                rc=1,
                                status="finalization_failed",
                                wrapper_run_id=run_id,
                                runtime_root=base,
                                receipt=receipt,
                                error_code="FAILURE_RECORD_WRITE_FAILED",
                                error_message="failed to persist latest success record",
                                child_command=child_command,
                            )
                        return 1
                observation.update(terminal_status="returned", return_code=rc)
                if return_result:
                    return _tick_cron_structured_result(
                        plan=plan,
                        rc=rc,
                        status="returned",
                        wrapper_run_id=run_id,
                        runtime_root=base,
                        receipt=receipt,
                        error_code=("TICK_EXEC_FAILED" if rc != 0 else None),
                        error_message=(f"tick child exited with rc={rc}" if rc != 0 else None),
                        child_command=child_command,
                    )
                return rc


def _install_tick_hang_diagnostics() -> None:
    """Install in the tick child when the CLI imports this module."""
    trace_path = os.environ.get("OM_TICK_HANG_TRACEBACK_PATH")
    if not trace_path:
        return
    path = Path(trace_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    trace = path.open("a", encoding="utf-8")
    faulthandler.register(signal.SIGUSR1, file=trace, all_threads=True)
    faulthandler.dump_traceback_later(
        max(0.1, float(os.environ["OM_TIMEOUT_SECONDS"]) - 30.0),
        file=trace,
    )

    def cleanup() -> None:
        faulthandler.cancel_dump_traceback_later()
        faulthandler.unregister(signal.SIGUSR1)
        trace.close()

    atexit.register(cleanup)


def _diagnose_tick_process_timeout(
    proc: subprocess.Popen[Any], exc: BaseException, env: dict[str, str],
) -> None:
    if isinstance(exc, subprocess.TimeoutExpired):
        trace_path = env.get("OM_TICK_HANG_TRACEBACK_PATH")
        if trace_path and Path(trace_path).exists():
            try:
                # Signal only the registered Python child, not its subprocesses.
                os.kill(proc.pid, signal.SIGUSR1)
                proc.wait(timeout=2.0)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass


def _drain_stream_to_stderr(pipe: Any, target: Any) -> None:
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
            try:
                target.write(text)
                target.flush()
            except Exception:
                pass
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _run_tick_process_group(
    *,
    command: list[str],
    cwd: str | Path | None,
    env: dict[str, str],
    timeout_seconds: int,
    terminate_grace_seconds: float = 5.0,
    timings: dict[str, float] | None = None,
    redirect_stdout_to_stderr: bool = False,
    stderr_stream: Any = None,
) -> subprocess.CompletedProcess[Any]:
    phases = timings if timings is not None else {}
    started = time.monotonic()
    deadline = resolve_tick_deadline(timeout_seconds=timeout_seconds, environ=env)
    if deadline is not None and time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired(command, timeout_seconds)
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": env,
        "start_new_session": True,
    }
    drain_thread: threading.Thread | None = None
    if redirect_stdout_to_stderr:
        target = stderr_stream if stderr_stream is not None else sys.stderr
        use_direct_fd = False
        if target is sys.__stderr__:
            try:
                target.fileno()
                use_direct_fd = True
            except Exception:
                use_direct_fd = False
        if use_direct_fd:
            popen_kwargs["stdout"] = target
        else:
            popen_kwargs["stdout"] = subprocess.PIPE
    proc = subprocess.Popen(command, **popen_kwargs)
    if redirect_stdout_to_stderr and popen_kwargs.get("stdout") == subprocess.PIPE and proc.stdout is not None:
        target = stderr_stream if stderr_stream is not None else sys.stderr
        drain_thread = threading.Thread(target=_drain_stream_to_stderr, args=(proc.stdout, target), daemon=True)
        drain_thread.start()
    try:
        returncode = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except BaseException as exc:
        phases["business_wait_seconds"] = time.monotonic() - started
        diagnostic_started = time.monotonic()
        try:
            _diagnose_tick_process_timeout(proc, exc, env)
        finally:
            phases["diagnostic_seconds"] = time.monotonic() - diagnostic_started
            cleanup_started = time.monotonic()
            try:
                _stop_tick_process_group(proc, terminate_grace_seconds)
            finally:
                if drain_thread is not None:
                    drain_thread.join(timeout=1.0)
                phases["cleanup_seconds"] = time.monotonic() - cleanup_started
        raise
    phases.update(business_wait_seconds=time.monotonic() - started, diagnostic_seconds=0.0, cleanup_seconds=0.0)
    if returncode:
        cleanup_started = time.monotonic()
        try:
            # A failed child can still have SDK descendants in our original group.
            _stop_tick_process_group(proc, terminate_grace_seconds)
        finally:
            phases["cleanup_seconds"] = time.monotonic() - cleanup_started
    if drain_thread is not None:
        drain_thread.join(timeout=1.0)
    return subprocess.CompletedProcess(command, int(returncode))


def _stop_tick_process_group(proc: subprocess.Popen[Any], grace_seconds: float) -> None:
    """Stop this wrapper's group and reap its child before its lock is released."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=max(0.1, float(grace_seconds)))
    except subprocess.TimeoutExpired:
        pass
    finally:
        # The direct child can exit while a descendant still ignores TERM.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


__all__ = ["TickCronPlan", "build_tick_cron_plan", "run_tick_cron"]


_install_tick_hang_diagnostics()
