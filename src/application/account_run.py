from __future__ import annotations

import os
import re
from concurrent.futures import CancelledError
from dataclasses import dataclass
from functools import partial
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Mapping

from domain.domain.engine import (
    AccountSchedulerDecisionView,
    build_failure_audit_fields,
    decide_account_scan_gate,
    decide_pipeline_execution_result,
)
from domain.domain.intermediate_objects import Decision, SchemaValidationError
from domain.domain.multi_tick import decide_should_notify
from domain.domain.tool_boundary import normalize_pipeline_subprocess_output
from src.application.account_config import (
    build_account_portfolio_source_plan as build_account_portfolio_source_plan,
    build_account_runtime_config as build_account_runtime_config,
)
from src.application.config_sections import (
    resolve_watchlist_config,
)
from src.application.close_advice_runner import run_close_advice
from src.application.roll_quote_refresh import refresh_roll_quote_evidence
from src.application.futu_portfolio_context import fetch_futu_portfolio_context
from src.application.portfolio_context_service import load_account_portfolio_context
from src.application.prepared_portfolio_context import (
    PreparedPortfolioContextError,
    load_prepared_portfolio_context,
)
from src.application.prepared_option_positions_context import (
    PreparedOptionPositionsContextError,
    load_prepared_option_positions_context,
)
from src.infrastructure.external_services import run_pipeline_script
from src.infrastructure.futu_gateway import check_fetch_control
from src.application.runtime_trigger_context import tick_subprocess_env
from src.infrastructure.io_utils import utc_now
from src.application.multi_tick.misc import (
    AccountResult,
    _safe_runlog_data,
    ensure_account_output_dir,
)
from src.application.multi_tick_audit import record_tick_latency
from src.application.tick_run_workspace import (
    AccountRunConfigAuthority,
    AccountRunConfigError,
    load_account_run_config,
    load_retained_account_run_config,
)
from src.application.experience_mode import experience_fields

from domain.storage import paths
from domain.storage.repositories import run_repo, state_repo
from domain.storage.no_follow import UnsafePathError


@dataclass(frozen=True)
class AccountRunRequest:
    acct: str
    base: Path
    account_config_authority: AccountRunConfigAuthority
    vpy: Path
    markets_to_run: list[str]
    scheduler_ms: int
    scheduler_view: Any
    notify_decision_by_account: dict[str, AccountSchedulerDecisionView | None]
    should_run_global: bool
    reason_global: str
    run_id: str
    run_dir: Path
    shared_required: Path
    accounts_root: Path
    prefetch_done: bool
    force_mode: bool = False
    allow_mutations: bool = True
    allow_notifications: bool = True
    prefetch_lock: Any | None = None
    prefetch_state: dict[str, Any] | None = None
    scan_decision_by_account: dict[str, dict[str, Any]] | None = None
    repo_root: Path | None = None
    symbols_arg: str | None = None
    required_data_snapshot_manifest: Path | None = None
    prepared_portfolio_context_manifest: Path | None = None
    prepared_portfolio_context_manifest_sha256: str | None = None
    prepared_option_positions_context_manifest: Path | None = None
    prepared_option_positions_context_manifest_sha256: str | None = None
    required_data_snapshot_status: str | None = None
    required_data_snapshot_sha256: str | None = None
    close_advice_required_data_plan: Path | None = None
    account_config_generation_frozen: bool = False
    has_wheel_scope: bool = False
    experience: bool = False
    account_display_name: str | None = None
    deadline: float | None = None
    cancelled: Callable[[], bool] | None = None


@dataclass(frozen=True)
class AccountRunOutcome:
    result: AccountResult
    acct_metrics: dict[str, Any]
    prefetch_done: bool
    ran_pipeline: bool
    scan_succeeded: bool | None = None


_ROLL_PORTFOLIO_REFRESH_AGE_SECONDS = 120
_ROLL_PORTFOLIO_REFRESH_MAX_AGE_SECONDS = 60


def _roll_portfolio_snapshot_age_seconds(
    context: Mapping[str, Any], *, now: datetime,
) -> float | None:
    snapshot = context.get("position_snapshot_input")
    if not isinstance(snapshot, Mapping):
        return None
    observed = snapshot.get("observed_at_utc") or snapshot.get("observed_at")
    if observed is None:
        return None
    try:
        value = datetime.fromisoformat(str(observed).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return (now - value).total_seconds()


def _has_open_short_call(context: Mapping[str, Any] | None) -> bool:
    """Covered-call roll advice is the only consumer of the refreshed stock proof."""
    if not isinstance(context, Mapping):
        return False
    rows = context.get("open_positions_min")
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("option_type") != "call" or row.get("side") != "short":
            continue
        try:
            contracts = int(row.get("contracts_open") or 0)
        except (TypeError, ValueError):
            continue
        if contracts > 0:
            return True
    return False


def _has_open_short_put(context: Mapping[str, Any] | None) -> bool:
    """Short-put roll advice anchors its window on the sealed option quotes."""
    if not isinstance(context, Mapping):
        return False
    rows = context.get("open_positions_min")
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("option_type") != "put" or row.get("side") != "short":
            continue
        try:
            contracts = int(row.get("contracts_open") or 0)
        except (TypeError, ValueError):
            continue
        if contracts > 0:
            return True
    return False


def _refresh_roll_portfolio_context(
    *,
    base: Path,
    account: str,
    config: Mapping[str, Any],
    prepared: Mapping[str, Any] | None,
    now: datetime,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Mapping[str, Any] | None:
    """Re-observe stock holdings when the sealed snapshot is near the roll window edge.

    Covered-call roll advice is actionable only while its position snapshot is
    fresh. The sealed snapshot is observed at the start of the scan, so by the
    time close advice runs it can have consumed most of the 300s window. Refresh
    it at the point of use; the sealed context stays the fallback when the live
    observation is unavailable or itself fails validation.
    """
    check_fetch_control(deadline, cancelled)
    if not isinstance(prepared, Mapping):
        return prepared
    age = _roll_portfolio_snapshot_age_seconds(prepared, now=now)
    if age is None or age < _ROLL_PORTFOLIO_REFRESH_AGE_SECONDS:
        return prepared
    portfolio_cfg = config.get("portfolio")
    broker = str(
        (portfolio_cfg if isinstance(portfolio_cfg, Mapping) else {}).get("broker") or "富途"
    )
    try:
        source = build_account_portfolio_source_plan(
            dict(config), account=account,
        ).requested_source
        refreshed = load_account_portfolio_context(
            market=broker,
            account=account,
            state_dir=paths.account_state_dir(Path(base), account),
            log=lambda _: None,
            runtime_config=dict(config),
            portfolio_source=str(source),
            fetch_futu_portfolio_context_fn=fetch_futu_portfolio_context,
            load_json_fn=lambda _: None,
            write_cache=False,
            required_position_asset_types=("stock",),
            now_utc=now,
            **({"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}),
        )
    except (TimeoutError, CancelledError):
        raise
    except Exception:
        check_fetch_control(deadline, cancelled)
        return prepared
    check_fetch_control(deadline, cancelled)
    refreshed_age = _roll_portfolio_snapshot_age_seconds(refreshed, now=now)
    snapshot = refreshed.get("position_snapshot_input")
    if (
        not isinstance(snapshot, Mapping)
        or refreshed.get("errors")
        or snapshot.get("errors")
        or refreshed_age is None
        or refreshed_age > _ROLL_PORTFOLIO_REFRESH_MAX_AGE_SECONDS
    ):
        return prepared
    return refreshed


def _pipeline_account_config_error_code(output: str) -> str | None:
    match = re.search(
        r"\[CONFIG_ERROR\][^\r\n]*\b(ACCOUNT_CONFIG_[A-Z0-9_]+)\b",
        str(output or ""),
    )
    return match.group(1) if match is not None else None


def _record_account_run_degraded(
    *,
    runlog,
    audit_fn: Callable[..., Any],
    run_id: str,
    account: str,
    action: str,
    exc: Exception,
    extra: dict[str, Any] | None = None,
) -> None:
    try:
        audit_kwargs: dict[str, Any] = {
            "run_id": run_id,
            "account": account,
            "status": "error",
            "message": str(exc),
        }
        if extra:
            audit_kwargs["extra"] = dict(extra)
        audit_fn("write", action, **audit_kwargs)
    except Exception:
        pass
    payload = {
        "account": account,
        "action": action,
        "error": str(exc),
    }
    if extra:
        payload.update(extra)
    runlog.safe_event(
        "account_run",
        "degraded",
        message=f"{action} failed for {account}: {exc}",
        data=_safe_runlog_data(payload),
    )


def _resolve_account_scan_decision(
    *,
    account: str,
    scan_decision_by_account: dict[str, dict[str, Any]] | None,
    should_run_global: bool,
    reason_global: str,
) -> tuple[bool, str]:
    should_run = bool(should_run_global)
    reason = str(reason_global)
    decisions = scan_decision_by_account if isinstance(scan_decision_by_account, dict) else {}
    account_key = str(account or "").strip()
    raw = decisions.get(account_key) or decisions.get(account_key.lower())
    if isinstance(raw, dict):
        if "should_run" in raw:
            should_run = bool(raw.get("should_run"))
        if "reason" in raw:
            reason = str(raw.get("reason") or "")
    return should_run, reason


def run_one_account(
    *,
    request: AccountRunRequest,
    runlog,
    audit_fn: Callable[..., Any],
    fail_schema_validation: Callable[..., Any],
) -> AccountRunOutcome:
    acct = str(request.acct).strip().lower()
    repo_root = (request.repo_root or request.base).resolve()
    config_loader = (
        load_retained_account_run_config
        if request.account_config_generation_frozen
        else load_account_run_config
    )
    cfg = config_loader(
        authority=request.account_config_authority,
        base=request.base,
        run_id=request.run_id,
        account=acct,
    )
    cfg_override = request.account_config_authority.state_path
    acct_out = request.accounts_root / acct
    acct_metrics = {
        "account": acct,
        "account_config_sha256": request.account_config_authority.account_config_sha256,
        "scheduler_ms": request.scheduler_ms,
        "pipeline_ms": None,
        "ran_scan": False,
        "ran_pipeline": False,
        "should_notify": False,
        "meaningful": False,
        "reason": "",
    }
    if request.experience:
        acct_metrics.update(
            experience_fields(str(request.account_display_name or ""))
        )
    try:
        run_repo.ensure_run_account_state_dir(request.base, request.run_id, acct)
    except UnsafePathError:
        raise
    except Exception as exc:
        _record_account_run_degraded(
            runlog=runlog,
            audit_fn=audit_fn,
            run_id=request.run_id,
            account=acct,
            action="ensure_run_account_state_dir",
            exc=exc,
        )

    ensure_account_output_dir(acct_out)
    acct_report_dir = run_repo.get_run_account_dir(request.base, request.run_id, acct)
    acct_state_dir = run_repo.get_run_account_state_dir(request.base, request.run_id, acct)
    audit_fn(
        "read",
        "validate_run_account_config",
        run_id=request.run_id,
        account=acct,
        status="ok",
        extra={
            "account_config_sha256": request.account_config_authority.account_config_sha256,
            "state_path": str(cfg_override),
        },
    )

    def _write_acct_run_state(name: str, payload: dict[str, Any]) -> None:
        try:
            state_repo.write_account_run_state(request.base, request.run_id, acct, name, payload)
            audit_fn("write", f"write_account_run_state:{name}", run_id=request.run_id, account=acct)
        except UnsafePathError:
            raise
        except Exception as exc:
            _record_account_run_degraded(
                runlog=runlog,
                audit_fn=audit_fn,
                run_id=request.run_id,
                account=acct,
                action=f"write_account_run_state:{name}",
                exc=exc,
            )

    def _write_account_metrics_state() -> None:
        payload = {
            "as_of_utc": utc_now(),
            "run_id": request.run_id,
            "account": acct,
            "markets_to_run": request.markets_to_run,
            "scheduler_ms": acct_metrics.get("scheduler_ms"),
            "pipeline_ms": acct_metrics.get("pipeline_ms"),
            "pipeline_started_at_utc": acct_metrics.get(
                "pipeline_started_at_utc"
            ),
            "ran_scan": acct_metrics.get("ran_scan"),
            "ran_pipeline": acct_metrics.get("ran_pipeline"),
            "should_notify": acct_metrics.get("should_notify"),
            "meaningful": acct_metrics.get("meaningful"),
            "reason": acct_metrics.get("reason"),
            "notification_type": acct_metrics.get("notification_type"),
            "run_dir": str(request.run_dir),
            "snapshot_status": request.required_data_snapshot_status,
            "snapshot_manifest_sha256": request.required_data_snapshot_sha256,
            "account_config_sha256": request.account_config_authority.account_config_sha256,
        }
        if request.experience:
            payload.update(experience_fields(str(request.account_display_name or "")))
        if "scan_outcome" in acct_metrics:
            payload["scan_outcome"] = acct_metrics["scan_outcome"]
        _write_acct_run_state("account_metrics.json", payload)

    def _prepared_option_integrity_failure(
        exc: Exception,
    ) -> AccountRunOutcome:
        failure_reason = "prepared_option_context_integrity_failed"
        acct_metrics["ran_scan"] = True
        acct_metrics["ran_pipeline"] = False
        acct_metrics["should_notify"] = False
        acct_metrics["meaningful"] = False
        acct_metrics["reason"] = failure_reason
        acct_metrics["error"] = str(exc)
        _write_account_metrics_state()
        audit_fn(
            "account_run",
            "prepared_option_context_integrity",
            run_id=request.run_id,
            account=acct,
            status="error",
            message=str(exc),
            extra={"error_type": type(exc).__name__},
        )
        runlog.safe_event(
            "prepared_option_positions_context",
            "error",
            error_code="PREPARED_OPTION_CONTEXT_INTEGRITY_FAILED",
            message=str(exc),
            data={"account": acct},
        )
        return AccountRunOutcome(
            result=AccountResult(
                account=acct,
                ran_scan=True,
                should_notify=False,
                decision_reason=failure_reason,
                notification_text="",
            ),
            acct_metrics=acct_metrics,
            prefetch_done=prefetch_done,
            ran_pipeline=False,
            scan_succeeded=False,
        )

    notify_decisions: dict[str, bool | dict[str, Any] | AccountSchedulerDecisionView] = {}
    for key, value in (request.notify_decision_by_account or {}).items():
        if value is not None:
            notify_decisions[key] = value
    should_notify_raw = False if request.experience else decide_should_notify(
        account=acct,
        notify_decision_by_account=notify_decisions,
        scheduler_decision=request.scheduler_view,
    )
    if request.experience:
        scan_should_run, scan_reason = True, "experience"
    else:
        scan_should_run, scan_reason = _resolve_account_scan_decision(
            account=acct,
            scan_decision_by_account=request.scan_decision_by_account,
            should_run_global=request.should_run_global,
            reason_global=request.reason_global,
        )
    try:
        decision = Decision.from_payload(
            {
                "schema_kind": "decision",
                "schema_version": "1.0",
                "account": acct,
                "should_run": bool(scan_should_run),
                "should_notify": bool(should_notify_raw),
                "reason": str(scan_reason),
            }
        )
    except SchemaValidationError as e:
        fail_schema_validation(stage="decision", exc=e, run_id=request.run_id)
        raise
    should_run = bool(decision.should_run)
    should_notify = bool(decision.should_notify)
    reason = str(decision.reason)

    acct_metrics["should_notify"] = bool(should_notify)
    acct_metrics["reason"] = str(reason)

    _write_account_metrics_state()

    scan_gate = decide_account_scan_gate(
        should_run=should_run,
        has_symbols=(
            (not request.markets_to_run)
            or bool(resolve_watchlist_config(cfg))
            or (request.has_wheel_scope and not request.experience)
        ),
        reason=reason,
    )
    if not bool(scan_gate.get("run_pipeline")):
        result_should_notify = bool(should_notify)
        acct_metrics["ran_scan"] = bool(scan_gate.get("ran_scan"))
        acct_metrics["should_notify"] = result_should_notify
        acct_metrics["meaningful"] = bool(scan_gate.get("meaningful"))
        acct_metrics["reason"] = str(scan_gate.get("result_reason") or reason)
        account_decision = (
            request.scan_decision_by_account.get(acct)
            if isinstance(request.scan_decision_by_account, dict)
            else None
        )
        if (
            not request.experience
            and isinstance(account_decision, dict)
            and account_decision.get("source") == "account_scheduler"
            and account_decision.get("should_run") is False
            and "error" not in account_decision
            and should_run is False
            and scan_gate.get("run_pipeline") is False
            and scan_gate.get("ran_scan") is False
        ):
            acct_metrics["scan_outcome"] = "scheduler_skipped"
        _write_account_metrics_state()
        return AccountRunOutcome(
            result=AccountResult(
                acct,
                bool(scan_gate.get("ran_scan")),
                result_should_notify,
                str(scan_gate.get("result_reason") or reason),
                "",
            ),
            acct_metrics=acct_metrics,
            prefetch_done=request.prefetch_done,
            ran_pipeline=False,
            scan_succeeded=None if acct_metrics.get("scan_outcome") == "scheduler_skipped" else False,
        )

    prefetch_done = bool(request.prefetch_done)
    acct_report_dir.mkdir(parents=True, exist_ok=True)

    runlog.safe_event(
        "snapshot_batches",
        "start",
        data=_safe_runlog_data({"account": acct}),
    )

    check_fetch_control(request.deadline, request.cancelled)
    t_pipe0 = monotonic()
    acct_metrics["pipeline_started_at_utc"] = utc_now()
    pipe = run_pipeline_script(
        vpy=request.vpy,
        base=repo_root,
        config=cfg_override,
        report_dir=acct_report_dir,
        state_dir=acct_state_dir,
        shared_required_data=request.shared_required,
        shared_context_dir=run_repo.get_run_state_dir(request.base, request.run_id),
        symbols_arg=request.symbols_arg,
        source_account_run_id=request.run_id,
        required_data_snapshot_manifest=request.required_data_snapshot_manifest,
        prepared_portfolio_context_manifest=(
            request.prepared_portfolio_context_manifest
        ),
        prepared_portfolio_context_manifest_sha256=(
            request.prepared_portfolio_context_manifest_sha256
        ),
        prepared_option_positions_context_manifest=(
            request.prepared_option_positions_context_manifest
        ),
        prepared_option_positions_context_manifest_sha256=(
            request.prepared_option_positions_context_manifest_sha256
        ),
        account_config_base=request.base,
        account_config_run_id=request.run_id,
        account_config_account=acct,
        account_config_sha256=(
            request.account_config_authority.account_config_sha256
        ),
        account_config_canonical_bytes=(
            request.account_config_authority.canonical_bytes
        ),
        capture_output=True,
        text=True,
        env=tick_subprocess_env(
            deadline=request.deadline,
            environ=dict(os.environ, PYTHONPATH=str(repo_root)),
        ),
        deadline=request.deadline,
        cancelled=request.cancelled,
        experience=request.experience,
        account_display_name=request.account_display_name,
    )
    acct_metrics["pipeline_ms"] = int((monotonic() - t_pipe0) * 1000)
    audit_fn(
        "tool_call",
        "run_pipeline",
        run_id=request.run_id,
        account=acct,
        status=("ok" if pipe.returncode == 0 else "error"),
        tool_name="run_pipeline",
        extra={"duration_ms": acct_metrics["pipeline_ms"], "returncode": int(pipe.returncode)},
    )
    pipeline_tool_dto = normalize_pipeline_subprocess_output(
        returncode=pipe.returncode,
        stdout=pipe.stdout or "",
        stderr=pipe.stderr or "",
    )
    pipeline_result = decide_pipeline_execution_result(
        returncode=int(pipeline_tool_dto.get("returncode") or 0)
    )
    if not bool(pipeline_result.get("ok")):
        output_text = ((pipe.stdout or "") + "\n" + (pipe.stderr or "")).strip()
        typed_config_code = _pipeline_account_config_error_code(output_text)
        audit_fn(
            "tool_call",
            "run_pipeline_result",
            run_id=request.run_id,
            account=acct,
            status="error",
            tool_name="run_pipeline",
            extra=build_failure_audit_fields(
                failure_kind="io_error",
                failure_stage="run_pipeline",
                failure_adapter=str(pipeline_tool_dto.get("adapter") or "pipeline"),
            ),
        )
        runlog.safe_event(
            "snapshot_batches",
            "error",
            duration_ms=acct_metrics["pipeline_ms"],
            error_code=typed_config_code or "PIPELINE_FAILED",
            message=f"pipeline failed for {acct}",
            data=_safe_runlog_data({"account": acct, "returncode": pipe.returncode}),
        )
        if output_text:
            tail = "\n".join(output_text.splitlines()[-60:])
            print(f"[ERR] pipeline failed ({acct})\n{tail}")
        result_should_notify = False if typed_config_code else bool(should_notify)
        acct_metrics["ran_scan"] = (
            False if typed_config_code else bool(pipeline_result.get("ran_scan"))
        )
        acct_metrics["should_notify"] = result_should_notify
        acct_metrics["meaningful"] = (
            False if typed_config_code else bool(pipeline_result.get("meaningful"))
        )
        result_reason = (
            typed_config_code.lower()
            if typed_config_code
            else str(pipeline_result.get("reason") or "pipeline failed")
        )
        acct_metrics["reason"] = result_reason
        if typed_config_code:
            acct_metrics["typed_reason"] = result_reason
            acct_metrics["error_code"] = typed_config_code
        _write_account_metrics_state()
        return AccountRunOutcome(
            result=AccountResult(
                acct,
                False if typed_config_code else bool(pipeline_result.get("ran_scan")),
                result_should_notify,
                result_reason,
                "",
            ),
            acct_metrics=acct_metrics,
            prefetch_done=prefetch_done,
            ran_pipeline=False,
            scan_succeeded=False,
        )

    runlog.safe_event(
        "snapshot_batches",
        "ok",
        duration_ms=acct_metrics["pipeline_ms"],
        data=_safe_runlog_data({"account": acct}),
    )
    t_post_pipeline = monotonic()

    prepared_option_context: dict[str, Any] | None = None
    if (
        not request.experience
        and request.prepared_option_positions_context_manifest is not None
    ):
        t_stage = monotonic()
        try:
            prepared_option_context = load_prepared_option_positions_context(
                manifest_path=(
                    request.prepared_option_positions_context_manifest
                ),
                expected_base=request.base,
                expected_run_id=request.run_id,
                expected_account=acct,
                expected_account_config_sha256=(
                    request.account_config_authority.account_config_sha256
                ),
                expected_manifest_sha256=(
                    request.prepared_option_positions_context_manifest_sha256
                ),
                expected_runtime_config=cfg,
            )
        except PreparedOptionPositionsContextError as exc:
            return _prepared_option_integrity_failure(exc)
        record_tick_latency(
            runlog=runlog,
            stage="account_prepared_option_context",
            started=t_stage,
            data={"account": acct},
        )

    experience_report_path = (acct_report_dir / "experience_report.md").resolve()
    text = (
        experience_report_path.read_text(encoding="utf-8", errors="replace").strip()
        if request.experience and experience_report_path.exists()
        else ""
    )

    close_advice_cfg = (cfg.get("close_advice") or {}) if isinstance(cfg, dict) else {}
    core_risk_active = (
        bool(close_advice_cfg.get("core_risk_enabled", True))
        and (_has_open_short_call(prepared_option_context) or _has_open_short_put(prepared_option_context))
        and request.close_advice_required_data_plan is not None
    )
    if not request.experience and (bool(close_advice_cfg.get("enabled", False)) or core_risk_active):
        try:
            prepared_portfolio = None
            t_stage = monotonic()
            if request.prepared_portfolio_context_manifest is not None:
                try:
                    prepared_portfolio = load_prepared_portfolio_context(
                        manifest_path=request.prepared_portfolio_context_manifest,
                        expected_base=request.base, expected_run_id=request.run_id,
                        expected_account=acct,
                        expected_account_config_sha256=request.account_config_authority.account_config_sha256,
                        expected_manifest_sha256=request.prepared_portfolio_context_manifest_sha256,
                        expected_runtime_config=cfg,
                    )
                except PreparedPortfolioContextError:
                    # A missing stock proof blocks CC rolls, while close/Put advice
                    # can still use the independently sealed option evidence.
                    prepared_portfolio = None
            record_tick_latency(
                runlog=runlog,
                stage="account_prepared_portfolio_context",
                started=t_stage,
                data={"account": acct, "loaded": prepared_portfolio is not None},
            )
            t_stage = monotonic()
            roll_refresh_gate = prepared_portfolio is not None and _has_open_short_call(
                prepared_option_context
            )
            quote_refresh_gate = _has_open_short_put(prepared_option_context)
            roll_refresh_used = False
            if roll_refresh_gate:
                sealed_portfolio = prepared_portfolio
                prepared_portfolio = _refresh_roll_portfolio_context(
                    base=request.base,
                    account=acct,
                    config=cfg,
                    prepared=prepared_portfolio,
                    now=datetime.now(timezone.utc),
                    deadline=request.deadline,
                    cancelled=request.cancelled,
                )
                roll_refresh_used = prepared_portfolio is not sealed_portfolio
            record_tick_latency(
                runlog=runlog,
                stage="account_roll_portfolio_refresh",
                started=t_stage,
                data={
                    "account": acct,
                    "gate": roll_refresh_gate,
                    "refreshed": roll_refresh_used,
                    "quote_refresh_gate": quote_refresh_gate,
                },
            )
            t_stage = monotonic()
            check_fetch_control(request.deadline, request.cancelled)
            raw_close_result = run_close_advice(
                config=cfg,
                context_path=(acct_state_dir / "option_positions_context.json").resolve(),
                required_data_root=request.shared_required,
                output_dir=acct_report_dir,
                base_dir=request.base,
                markets_to_run=request.markets_to_run,
                required_data_snapshot_manifest=(
                    request.required_data_snapshot_manifest
                ),
                required_data_snapshot_run_id=request.run_id,
                close_advice_required_data_plan=(
                    request.close_advice_required_data_plan
                ),
                account=acct,
                context_override=prepared_option_context,
                portfolio_context_override=prepared_portfolio,
                roll_quote_refresh_fn=(
                    partial(refresh_roll_quote_evidence, deadline=request.deadline, cancelled=request.cancelled)
                    if quote_refresh_gate else None
                ),
                required_data_snapshot_manifest_sha256=(
                    request.required_data_snapshot_sha256
                ),
            )
            check_fetch_control(request.deadline, request.cancelled)
            record_tick_latency(
                runlog=runlog,
                stage="account_close_advice",
                started=t_stage,
                data={"account": acct},
            )
            close_result: dict[str, Any] = raw_close_result if isinstance(raw_close_result, dict) else {}
            snapshot_authority_invalid = (
                str(close_result.get("snapshot_authority") or "")
                .strip()
                .lower()
                == "invalid"
            )
            audit_fn(
                "tool_call",
                "close_advice",
                run_id=request.run_id,
                account=acct,
                status=("error" if snapshot_authority_invalid else "ok"),
                tool_name="close_advice",
                extra={
                    "result_status": close_result.get("status"),
                    "snapshot_authority": close_result.get(
                        "snapshot_authority"
                    ),
                    "rows": close_result.get("rows"),
                    "notify_rows": close_result.get("notify_rows"),
                    "quote_issue_rows": close_result.get("quote_issue_rows"),
                    "flag_counts": close_result.get("flag_counts"),
                },
            )
            if snapshot_authority_invalid:
                failure_reason = (
                    "required_data_snapshot_integrity_failed"
                )
                acct_metrics["ran_scan"] = True
                acct_metrics["ran_pipeline"] = False
                acct_metrics["should_notify"] = False
                acct_metrics["meaningful"] = False
                acct_metrics["reason"] = failure_reason
                acct_metrics["close_advice_status"] = close_result.get(
                    "status"
                )
                _write_account_metrics_state()
                runlog.safe_event(
                    "close_advice",
                    "error",
                    error_code="REQUIRED_DATA_SNAPSHOT_INTEGRITY_FAILED",
                    message=(
                        f"frozen required-data authority failed for {acct}"
                    ),
                    data=_safe_runlog_data(
                        {
                            "account": acct,
                            "reason": failure_reason,
                            "integrity_failure": close_result.get(
                                "integrity_failure"
                            ),
                        }
                    ),
                )
                return AccountRunOutcome(
                    result=AccountResult(
                        acct,
                        True,
                        False,
                        failure_reason,
                        "",
                    ),
                    acct_metrics=acct_metrics,
                    prefetch_done=prefetch_done,
                    ran_pipeline=False,
                    scan_succeeded=False,
                )
        except (TimeoutError, CancelledError):
            raise
        except Exception as exc:
            check_fetch_control(request.deadline, request.cancelled)
            audit_fn(
                "tool_call",
                "close_advice",
                run_id=request.run_id,
                account=acct,
                status="error",
                tool_name="close_advice",
                message=str(exc),
            )
            runlog.safe_event("close_advice", "error", message=f"close advice failed for {acct}: {exc}")

    acct_metrics["ran_scan"] = True
    acct_metrics["ran_pipeline"] = True
    acct_metrics["should_notify"] = bool(should_notify)
    acct_metrics["reason"] = str(reason)
    _write_account_metrics_state()
    record_tick_latency(
        runlog=runlog,
        stage="account_post_pipeline",
        started=t_post_pipeline,
        data={"account": acct},
    )
    return AccountRunOutcome(
        result=AccountResult(acct, True, False if request.experience else bool(should_notify), reason, text),
        acct_metrics=acct_metrics,
        prefetch_done=prefetch_done,
        ran_pipeline=True,
        scan_succeeded=True,
    )
