from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any, Callable, TypeVar

from domain.domain.engine import decide_account_scan_gate
from domain.domain.multi_tick import decide_should_notify
from domain.storage.repositories import run_repo, state_repo
from src.application.account_run import (
    AccountRunOutcome,
    AccountRunRequest,
    _resolve_account_scan_decision,
    build_account_runtime_config,
    run_one_account,
)
from src.application.account_config import (
    normalize_account_label,
)
from src.application.config_sections import resolve_watchlist_config
from src.application.multi_tick.misc import AccountResult
from src.application.multi_tick_audit import (
    prepared_context_phase,
    prepared_context_timing_scope,
    record_tick_latency,
)
from src.application.multi_tick.required_data_prefetch import prefetch_required_data
from src.application.prepared_portfolio_context import (
    PREPARED_PORTFOLIO_CONTEXT_SCHEMA,
    PreparedPortfolioContextError,
    load_prepared_portfolio_context,
    load_prepared_portfolio_context_receipt,
    prepare_portfolio_contexts,
)
from src.application.prepared_option_positions_context import (
    PreparedOptionPositionsBatch,
    load_prepared_option_positions_context_receipt,
    prepare_option_positions_contexts,
)
from src.application.required_data_prefetch_planning import (
    build_cross_account_prefetch_config,
    merge_close_advice_requirements_into_prefetch_config,
    merge_wheel_requirements_into_prefetch_config,
)
from src.application.close_advice_required_data import (
    PLAN_FILE_NAME,
    build_close_advice_required_data_plan,
    enrich_close_advice_required_data_plan_bounded,
    publish_close_advice_required_data_plan,
)
from domain.domain.portfolio_scope import portfolio_scope_id
from src.application.ledger.api import (
    attach_event_strategy_metadata,
    decision_state_snapshot,
    open_position_ledger_from_data_config,
    resolve_position_data_config_path,
)
from src.application.quality.gate import QualityGateBlocked, assert_quality_allows
from src.infrastructure.futu_gateway import check_fetch_control
from src.application.required_data_snapshot import (
    retire_required_data_snapshot_shadows,
    seal_required_data_snapshot,
)
from src.application.candidate_snapshot_manifest import (
    CANDIDATE_SNAPSHOT_MANIFEST_FILE,
    load_candidate_snapshot_bundle,
)
from src.application.runtime_portfolio_snapshot import (
    RuntimePortfolioSnapshotError,
    assemble_runtime_portfolio_snapshot,
    publish_runtime_portfolio_snapshot,
)
from src.application.source_receipts import sha256_bytes
from src.application.current_fx_run import seal_run_fx_snapshot
from src.application.experience_mode import (
    resolve_experience_account_display_name,
)
from src.application.tick_run_workspace import (
    AccountRunConfigAuthority,
    AccountRunConfigError,
    load_account_run_config,
    publish_account_run_config,
    read_account_run_state_bytes_safely,
    write_account_run_state_bytes_once_safely,
    write_account_run_state_json_safely,
)


T = TypeVar("T")


def to_positive_int(value: object, default: int) -> int:
    try:
        parsed = int(value)  # pyright: ignore[reportArgumentType]
    except Exception:
        parsed = int(default)
    return max(1, parsed)


def resolve_account_run_max_workers(cfg: Mapping[str, object], account_count: int) -> int:
    if account_count <= 1:
        return 1
    runtime_cfg = cfg.get("runtime")
    runtime = runtime_cfg if isinstance(runtime_cfg, Mapping) else {}
    raw_workers = runtime.get("multi_account_max_workers")
    if raw_workers is None:
        raw_workers = runtime.get("account_max_workers")
    if raw_workers is None:
        # Default to full parallelism: account scans are pure local filtering over a
        # shared prefetched snapshot (no extra OpenD calls), so running all accounts
        # concurrently keeps every account's decision moment close to the snapshot
        # receipt and avoids the trailing account's shared snapshot going stale.
        # Operators may still set an explicit value to cap parallelism deliberately.
        return account_count
    workers = to_positive_int(raw_workers, account_count)
    return min(account_count, workers)


def resolve_default_account(default_account: str | None, accounts: list[str]) -> str:
    account_ids = [str(a).strip().lower() for a in (accounts or []) if str(a).strip()]
    if not account_ids:
        raise SystemExit("[CONFIG_ERROR] at least one account is required")
    if default_account is None:
        return account_ids[0]
    resolved = str(default_account).strip().lower()
    if not resolved:
        raise SystemExit("[CONFIG_ERROR] --default-account cannot be empty")
    if resolved not in account_ids:
        raise SystemExit(
            "[CONFIG_ERROR] --default-account must be one of active accounts: "
            + ", ".join(account_ids)
        )
    return resolved


def run_account_outcomes(
    *,
    account_ids: list[str],
    max_workers: int,
    run_account_fn: Callable[[str], T],
) -> list[T]:
    if len(account_ids) <= 1 or max_workers <= 1:
        return [run_account_fn(acct) for acct in account_ids]

    outcomes_by_account: dict[str, T] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_by_account = {
            executor.submit(run_account_fn, acct): acct
            for acct in account_ids
        }
        for future in as_completed(future_by_account):
            acct = future_by_account[future]
            outcomes_by_account[acct] = future.result()

    return [outcomes_by_account[acct] for acct in account_ids]



@dataclass(frozen=True)
class TickAccountExecutionRequest:
    account_ids: list[str]
    account_workers: int
    base: Path
    base_cfg: dict[str, Any]
    cfg_path: Path
    vpy: Path
    markets_to_run: list[str]
    scheduler_ms: int
    scheduler_view: Any
    notify_decision_by_account: dict[str, Any]
    should_run_global: bool
    reason_global: str
    run_id: str
    run_dir: Path
    shared_required: Path
    accounts_root: Path
    force_mode: bool
    smoke: bool
    no_send: bool
    scan_decision_by_account: dict[str, dict[str, Any]]
    state_path: Path
    scheduler_schedule_key: str
    runlog: Any
    audit_helper: Any
    repo_root: Path | None = None
    symbols_arg: str | None = None
    trigger_kind: str = "manual"
    experience: bool = False
    deadline: float | None = None
    cancelled: Callable[[], bool] | None = None


@dataclass(frozen=True)
class RuntimePortfolioSnapshotShadowTask:
    account: str
    account_config_authority: AccountRunConfigAuthority | None
    prepared_portfolio_manifest_path: Path | None
    prepared_portfolio_manifest_sha256: str | None
    prepared_option_manifest_path: Path | None
    prepared_option_manifest_sha256: str | None
    required_data_manifest_path: Path | None


@dataclass(frozen=True)
class TickAccountExecutionOutcome:
    results: list[Any]
    account_metrics: list[dict[str, Any]]
    ran_any_pipeline: bool
    ran_pipeline_accounts: list[str]
    scheduled_scan_targets_by_account: dict[str, str | None]
    prefetch_invocation_count: int = 0
    snapshot_status: str | None = None
    snapshot_manifest_sha256: str | None = None
    prepared_context_metrics: tuple[dict[str, Any], ...] = ()
    runtime_portfolio_snapshot_shadow_tasks: tuple[
        RuntimePortfolioSnapshotShadowTask, ...
    ] = ()
    scan_outcomes: dict[str, bool | None] = field(default_factory=dict)


def _build_close_advice_barrier_plan(
    *,
    request: TickAccountExecutionRequest,
    scanning_configs: dict[str, dict[str, Any]],
    candidate_config: dict[str, Any],
    run_state_dir: Path,
    run_started_at_utc: datetime,
    position_records_by_account: Mapping[
        str, list[dict[str, Any]]
    ] | None = None,
    unavailable_by_account: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], Path]:
    records_by_account: dict[str, list[dict[str, Any]]] = {
        str(account).strip().lower(): list(records)
        for account, records in (position_records_by_account or {}).items()
    }
    unavailable: dict[str, str] = {
        str(account).strip().lower(): str(reason)
        for account, reason in (unavailable_by_account or {}).items()
    }
    if position_records_by_account is None:
        repos_by_path: dict[Path, Any] = {}
        for account in sorted(scanning_configs):
            config = scanning_configs[account]
            close_cfg = (
                config.get("close_advice")
                if isinstance(config.get("close_advice"), Mapping)
                else {}
            )
            if not bool(close_cfg.get("enabled", False)):
                continue
            try:
                data_config_path = resolve_position_data_config_path(
                    base=request.base,
                    cfg=config,
                    config_path=request.cfg_path,
                ).resolve()
                if data_config_path not in repos_by_path:
                    _resolved_path, repo = open_position_ledger_from_data_config(
                        base=request.base,
                        data_config=data_config_path,
                    )
                    repos_by_path[data_config_path] = repo
                snapshot = decision_state_snapshot(
                    repos_by_path[data_config_path],
                    account=account,
                    portfolio_scope_id=portfolio_scope_id(account),
                )
                if snapshot.get("snapshot_status") != "trusted":
                    unavailable[account] = "option_decision_snapshot_unavailable"
                    continue
                records_by_account[account] = attach_event_strategy_metadata(
                    snapshot["account_position_lots"], snapshot.get("trade_events"),
                )
            except Exception as exc:
                unavailable[account] = (
                    f"position_ledger_unavailable:{type(exc).__name__}"
                )
    else:
        for account, config in sorted(scanning_configs.items()):
            close_cfg = (
                config.get("close_advice")
                if isinstance(config.get("close_advice"), Mapping)
                else {}
            )
            if (
                bool(close_cfg.get("enabled", False))
                and account not in records_by_account
                and account not in unavailable
            ):
                unavailable[account] = "prepared_option_context_missing"

    plan = build_close_advice_required_data_plan(
        run_id=request.run_id,
        run_started_at_utc=run_started_at_utc,
        account_configs=scanning_configs,
        base_config=request.base_cfg,
        markets_to_run=request.markets_to_run,
        position_records_by_account=records_by_account,
        unavailable_by_account=unavailable,
        include_roll_candidates=True,
    )
    blocked_markets_by_account: dict[str, dict[str, str]] = {}
    for account, account_plan in sorted((plan.get("accounts") or {}).items()):
        if not isinstance(account_plan, Mapping):
            continue
        markets = sorted(
            {
                str(requirement.get("market") or "").strip().upper()
                for requirement in account_plan.get("requirements") or []
                if isinstance(requirement, Mapping)
                and str(requirement.get("planning_status") or "ready") == "ready"
                and str(requirement.get("market") or "").strip().upper()
                in {"US", "HK"}
            }
        )
        for market in markets:
            try:
                assert_quality_allows(
                    "close_advice",
                    account=account,
                    market=market.lower(),
                )
            except QualityGateBlocked as exc:
                blocked_markets_by_account.setdefault(account, {})[market] = (
                    f"quality_gate_blocked:{exc.reason_code}"
                )
    if blocked_markets_by_account:
        plan = build_close_advice_required_data_plan(
            run_id=request.run_id,
            run_started_at_utc=run_started_at_utc,
            account_configs=scanning_configs,
            base_config=request.base_cfg,
            markets_to_run=request.markets_to_run,
            position_records_by_account=records_by_account,
            unavailable_by_account=unavailable,
            blocked_markets_by_account=blocked_markets_by_account,
            include_roll_candidates=True,
        )
    merged_config, plan = merge_close_advice_requirements_into_prefetch_config(
        candidate_config=candidate_config,
        requirements_plan=plan,
    )
    plan_path = (Path(run_state_dir) / PLAN_FILE_NAME).resolve()
    publish_close_advice_required_data_plan(
        path=plan_path,
        payload=plan,
    )
    return merged_config, plan_path


def _retire_required_data_shadows_after_manifest(
    *,
    request: TickAccountExecutionRequest,
    manifest_path: Path,
    manifest: Mapping[str, Any],
    manifest_bytes: bytes,
    trigger: str,
) -> dict[str, int]:
    try:
        summary = retire_required_data_snapshot_shadows(
            manifest_path=manifest_path,
            required_data_root=request.shared_required,
            manifest=manifest,
            manifest_bytes=manifest_bytes,
        )
    except Exception:
        summary = {
            "removed_files": 0,
            "removed_bytes": 0,
            "absent_files": 0,
            "failed_files": 1,
        }
    event = {"trigger": trigger, **summary}
    status = "ok" if summary["failed_files"] == 0 else "degraded"
    try:
        request.audit_helper.audit(
            "cleanup",
            "required_data_shadow_cleanup",
            run_id=request.run_id,
            status=status,
            extra=event,
        )
    except Exception:
        pass
    try:
        request.runlog.safe_event(
            "required_data_shadow_cleanup",
            status,
            data=event,
        )
    except Exception:
        pass
    return summary


def _prepare_frozen_account_configs(
    request: TickAccountExecutionRequest,
    account_ids: list[str],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, AccountRunConfigAuthority],
    dict[str, AccountRunConfigError],
    list[str],
]:
    account_configs: dict[str, dict[str, Any]] = {}
    account_config_authorities: dict[str, AccountRunConfigAuthority] = {}
    account_config_errors: dict[str, AccountRunConfigError] = {}
    for account in account_ids:
        try:
            config = build_account_runtime_config(
                base_cfg=request.base_cfg,
                cfg_path=request.cfg_path,
                account=account,
                markets_to_run=request.markets_to_run,
                symbols_arg=request.symbols_arg,
            )
            authority = publish_account_run_config(
                base=request.base,
                run_id=request.run_id,
                account=account,
                config=config,
            )
            account_configs[account] = load_account_run_config(
                authority=authority,
                base=request.base,
                run_id=request.run_id,
                account=account,
            )
            account_config_authorities[account] = authority
            try:
                request.audit_helper.audit(
                    "write",
                    "publish_run_account_config",
                    run_id=request.run_id,
                    account=account,
                    status="ok",
                    extra={
                        "account_config_sha256": authority.account_config_sha256,
                        "state_path": str(authority.state_path),
                    },
                )
            except Exception:
                pass
        except AccountRunConfigError as exc:
            account_config_errors[account] = exc
        except Exception as exc:
            account_config_errors[account] = AccountRunConfigError(
                "ACCOUNT_CONFIG_BUILD_FAILED",
                f"failed to build account runtime config: {type(exc).__name__}",
            )
    scanning_accounts = [
        account
        for account in account_ids
        if account in account_configs
        if _account_pipeline_is_required(
            request=request,
            account=account,
            cfg=account_configs[account],
        )
    ]
    # Freeze every published account generation before any account branch can
    # create its workspace, including accounts whose scan predicate is false.
    for account in list(account_configs):
        try:
            account_configs[account] = load_account_run_config(
                authority=account_config_authorities[account],
                base=request.base,
                run_id=request.run_id,
                account=account,
            )
        except AccountRunConfigError as exc:
            account_config_errors[account] = exc
    scanning_accounts = [
        account
        for account in scanning_accounts
        if account not in account_config_errors
    ]
    return account_configs, account_config_authorities, account_config_errors, scanning_accounts


def _resolve_experience_account_display_names(
    request: TickAccountExecutionRequest,
    scanning_accounts: list[str],
    account_configs: dict[str, dict[str, Any]],
) -> dict[str, str]:
    account_display_names: dict[str, str] = {}
    if not request.experience:
        return account_display_names
    for account in scanning_accounts:
        try:
            account_display_names[account] = (
                resolve_experience_account_display_name(
                    config=account_configs[account],
                    account=account,
                )
            )
            request.audit_helper.audit(
                "read",
                "account_metadata",
                run_id=request.run_id,
                account=account,
                status="ok",
            )
        except Exception as exc:
            account_display_names[account] = "模拟账户名称不可用"
            request.audit_helper.audit(
                "read",
                "account_metadata_unavailable",
                run_id=request.run_id,
                account=account,
                status="degraded",
                extra={"error_type": type(exc).__name__},
            )
    return account_display_names


def _validate_prepared_portfolio_manifests(
    *,
    request: TickAccountExecutionRequest,
    prepared: Mapping[str, Mapping[str, Any]],
    scanning_configs: dict[str, dict[str, Any]],
    scanning_config_authorities: Mapping[str, AccountRunConfigAuthority],
    account_configs: dict[str, dict[str, Any]],
    account_config_errors: dict[str, AccountRunConfigError],
    fx_snapshot_sha256: str | None,
    prepared_context_metrics: list[dict[str, Any]],
    prepared_contexts: dict[str, dict[str, Any]],
    prepared_manifest_paths: dict[str, Path],
    prepared_manifest_sha256_by_account: dict[str, str],
) -> set[str]:
    invalid_prepared_accounts: set[str] = set()
    for account, manifest in prepared.items():
        with prepared_context_phase("portfolio_authority", account=account):
            prepared_context_metrics.append(
                {
                    key: manifest.get(key)
                    for key in (
                        "account",
                        "status",
                        "reason",
                        "deadline_seconds",
                        "preparation_started_at_utc",
                        "deadline_at_utc",
                        "child_finished_at_utc",
                        "promoted_at_utc",
                        "worker_returncode",
                        "account_config_sha256",
                        "error_code",
                    )
                    if manifest.get(key) is not None
                }
            )
            manifest_path = Path(str(manifest["manifest_path"])).resolve()
            try:
                with prepared_context_phase("portfolio_config", account=account):
                    account_configs[account] = load_account_run_config(
                        authority=scanning_config_authorities[account],
                        base=request.base,
                        run_id=request.run_id,
                        account=account,
                    )
                    scanning_configs[account] = account_configs[account]
            except AccountRunConfigError as exc:
                account_config_errors[account] = exc
                invalid_prepared_accounts.add(account)
                continue
            error_code = str(manifest.get("error_code") or "").strip().upper()
            if error_code.startswith("ACCOUNT_CONFIG_"):
                account_config_errors[account] = AccountRunConfigError(
                    error_code,
                    str(manifest.get("reason") or "prepared account config invalid"),
                )
                invalid_prepared_accounts.add(account)
                continue
            try:
                with prepared_context_phase("portfolio_context", account=account):
                    prepared_context = load_prepared_portfolio_context(
                        manifest_path=manifest_path,
                        expected_base=request.base,
                        expected_run_id=request.run_id,
                        expected_account=account,
                        expected_account_config_sha256=(
                            scanning_config_authorities[
                                account
                            ].account_config_sha256
                        ),
                        expected_manifest_sha256=str(
                            manifest.get("manifest_sha256") or ""
                        ),
                        expected_runtime_config=scanning_configs[account],
                    )
            except PreparedPortfolioContextError as exc:
                account_config_errors[account] = AccountRunConfigError(
                    "ACCOUNT_CONFIG_PREPARED_CONTEXT_INVALID",
                    str(exc),
                )
                invalid_prepared_accounts.add(account)
                continue
            if not isinstance(prepared_context, dict):
                account_config_errors[account] = AccountRunConfigError(
                    "ACCOUNT_CONFIG_PREPARED_CONTEXT_INVALID",
                    str(
                        manifest.get("reason")
                        or "prepared portfolio context is unavailable"
                    ),
                )
                invalid_prepared_accounts.add(account)
                continue
            if fx_snapshot_sha256 is not None and prepared_context.get("fx_snapshot_sha256") != fx_snapshot_sha256:
                account_config_errors[account] = AccountRunConfigError(
                    "ACCOUNT_CONFIG_PREPARED_CONTEXT_INVALID",
                    "prepared portfolio FX snapshot mismatch",
                )
                invalid_prepared_accounts.add(account)
                continue
            prepared_contexts[account] = prepared_context
            prepared_manifest_paths[account] = manifest_path
            prepared_manifest_sha256_by_account[account] = str(
                manifest.get("manifest_sha256") or ""
            )
    return invalid_prepared_accounts


def _validate_prepared_option_manifests(
    *,
    request: TickAccountExecutionRequest,
    prepared_options: PreparedOptionPositionsBatch,
    scanning_configs: Mapping[str, dict[str, Any]],
    scanning_config_authorities: Mapping[str, AccountRunConfigAuthority],
    prepared_contexts: Mapping[str, dict[str, Any]],
    prepared_manifest_sha256_by_account: Mapping[str, str],
    prepared_option_unavailable_by_account: Mapping[str, str],
    account_config_errors: dict[str, AccountRunConfigError],
    fx_snapshot_sha256: str | None,
    prepared_option_manifest_paths: dict[str, Path],
    prepared_option_manifest_sha256_by_account: dict[str, str],
) -> set[str]:
    invalid_prepared_option_accounts: set[str] = set()
    for account in sorted(scanning_configs):
        if request.experience:
            continue
        with prepared_context_phase("prepared_option_authority", account=account):
            manifest = prepared_options.manifests.get(account)
            if (
                not isinstance(manifest, Mapping)
                or str(manifest.get("status") or "").strip().lower()
                != "ready"
            ):
                reason = (
                    str((manifest or {}).get("reason") or "").strip()
                    if isinstance(manifest, Mapping)
                    else ""
                )
                if not reason:
                    reason = prepared_option_unavailable_by_account.get(
                        account,
                        "prepared option context unavailable",
                    )
                account_config_errors[account] = AccountRunConfigError(
                    "ACCOUNT_CONFIG_PREPARED_OPTION_CONTEXT_INVALID",
                    reason,
                )
                invalid_prepared_option_accounts.add(account)
                continue
            manifest_path = Path(str(manifest.get("manifest_path") or ""))
            manifest_sha256 = str(
                manifest.get("manifest_sha256") or ""
            ).strip().lower()
            if (
                not manifest_path.is_file()
                or len(manifest_sha256) != 64
                or (fx_snapshot_sha256 is not None and manifest.get("run_fx_snapshot_sha256") != fx_snapshot_sha256)
                or any(
                    character not in "0123456789abcdef"
                    for character in manifest_sha256
                )
            ):
                account_config_errors[account] = AccountRunConfigError(
                    "ACCOUNT_CONFIG_PREPARED_OPTION_CONTEXT_INVALID",
                    "prepared option context authority is incomplete",
                )
                invalid_prepared_option_accounts.add(account)
                continue
            prepared_option_manifest_paths[account] = manifest_path.resolve()
            prepared_option_manifest_sha256_by_account[account] = (
                manifest_sha256
            )
        if not request.smoke and "evaluation_position_receipt" in prepared_contexts.get(account, {}):
            error_type: str | None = None
            try:
                from src.application.performance.evaluation_archive import retain_prepared_book

                stored = retain_prepared_book(
                    root=request.base, run_id=request.run_id, account=account,
                    config=scanning_configs[account],
                    config_digest=scanning_config_authorities[account].account_config_sha256,
                    portfolio_digest=prepared_manifest_sha256_by_account[account],
                    option_digest=manifest_sha256,
                )
            except Exception as exc:
                # Evidence storage is best effort and cannot interrupt portfolio decisions.
                stored = False
                error_type = type(exc).__name__
            event_data: dict[str, Any] = {"account": account}
            if error_type is not None:
                event_data["error_type"] = error_type
            request.runlog.safe_event(
                "option_performance_position_evidence",
                "ok" if stored else "degraded",
                data=event_data,
            )
    return invalid_prepared_option_accounts


def _prefetch_and_seal_required_data_barrier(
    *,
    request: TickAccountExecutionRequest,
    scanning_configs: Mapping[str, dict[str, Any]],
    union_cfg: dict[str, Any],
    run_state_dir: Path,
    run_started_at_utc: datetime,
    prepared_option_records_by_account: Mapping[str, list[dict[str, Any]]],
    prepared_option_unavailable_by_account: Mapping[str, str],
) -> tuple[Path | None, str | None, str | None, str | None, bool, bool, int, Path | None]:
    close_advice_required_data_plan_path: Path | None = None
    try:
        if scanning_configs and not request.experience:
            (
                union_cfg,
                close_advice_required_data_plan_path,
            ) = _build_close_advice_barrier_plan(
                request=request,
                scanning_configs=scanning_configs,
                candidate_config=union_cfg,
                run_state_dir=run_state_dir,
                run_started_at_utc=run_started_at_utc,
                position_records_by_account=prepared_option_records_by_account,
                unavailable_by_account=prepared_option_unavailable_by_account,
            )
    except Exception as exc:
        request.audit_helper.audit(
            "plan",
            "close_advice_required_data_plan",
            run_id=request.run_id,
            status="error",
            message=str(exc),
            extra={"error_type": type(exc).__name__},
        )
        request.runlog.safe_event(
            "close_advice_required_data_plan",
            "degraded",
            message=str(exc),
            data={"error_type": type(exc).__name__},
        )
    request.runlog.safe_event(
        "fetch_chain_cache",
        "start",
        data={"accounts": sorted(scanning_configs)},
    )
    required_data_prefetch_started = monotonic()
    prefetch_invocation_count = 0
    snapshot_manifest_path: Path | None = None
    snapshot_manifest_sha256: str | None = None
    snapshot_status: str | None = None
    barrier_reason: str | None = None
    market_closed_skip = False
    prefetch_done = False
    try:
        if not scanning_configs:
            raise PreparedPortfolioContextError(
                "no account with valid config authority remains"
            )
        prefetch_invocation_count += 1
        with prepared_context_phase(
            "required_data_fetch", runlog=None if request.experience else request.runlog, measure_cpu=True,
        ):
            prefetch_summary = prefetch_required_data(
                runlog=None if request.experience else request.runlog,
                vpy=request.vpy,
                base=request.base,
                repo_root=(request.repo_root or request.base),
                cfg=union_cfg,
                shared_required=request.shared_required,
                force_refresh=bool(request.force_mode),
                producer_run_id=request.run_id,
                scan_at_utc=run_started_at_utc,
                deadline=request.deadline,
                cancelled=request.cancelled,
                allow_atm_iv_history_write=(not request.experience and not request.smoke),
            )
        if close_advice_required_data_plan_path is not None:
            with prepared_context_phase(
                "required_data_calendar", runlog=None if request.experience else request.runlog, measure_cpu=True,
            ):
                calendar_error = enrich_close_advice_required_data_plan_bounded(
                    plan_path=close_advice_required_data_plan_path,
                    expected_run_id=request.run_id,
                    python=request.vpy,
                    repo_root=request.repo_root or request.base,
                    deadline=request.deadline,
                    cancelled=request.cancelled,
                )
            if calendar_error:
                request.runlog.safe_event(
                    "close_advice_calendar", "degraded", message=calendar_error,
                )
        with prepared_context_phase(
            "required_data_seal", runlog=None if request.experience else request.runlog, measure_cpu=True,
        ):
            snapshot_manifest_path = (
                run_state_dir / "required_data_snapshot_manifest.json"
            ).resolve()
            manifest = seal_required_data_snapshot(
                manifest_path=snapshot_manifest_path,
                required_data_root=request.shared_required,
                run_id=request.run_id,
                prefetch_summary=prefetch_summary,
                close_advice_required_data_plan_path=(
                    close_advice_required_data_plan_path
                ),
            )
            manifest_bytes = snapshot_manifest_path.read_bytes()
            manifest_hash = sha256_bytes(manifest_bytes)
            snapshot_manifest_sha256 = manifest_hash
            prefetch_summary = dict(prefetch_summary)
            prefetch_summary.update(
                {
                    "snapshot_manifest_relpath": snapshot_manifest_path.relative_to(
                        request.run_dir
                    ).as_posix(),
                    "snapshot_manifest_sha256": manifest_hash,
                    "snapshot_status": manifest["status"],
                }
            )
        with prepared_context_phase(
            "required_data_publish_cleanup", runlog=None if request.experience else request.runlog, measure_cpu=True,
        ):
            _publish_prefetch_summary_to_accounts(
                request=request,
                accounts=list(scanning_configs),
                payload=prefetch_summary,
            )
            snapshot_status = str(manifest["status"])
            prefetch_done = True
            _retire_required_data_shadows_after_manifest(
                request=request,
                manifest_path=snapshot_manifest_path,
                manifest=manifest,
                manifest_bytes=manifest_bytes,
                trigger="new_seal",
            )
            all_symbols_market_closed = (
                snapshot_status == "failed"
                and (not request.experience)
                and _is_all_symbols_market_closed(manifest, prefetch_summary)
            )
            prefetch_event_status = (
                "ok"
                if snapshot_status in {"complete", "partial"}
                else "skip" if all_symbols_market_closed else "error"
            )
            prefetch_event_extra: dict[str, Any] = {
                "snapshot_status": snapshot_status,
                "manifest_sha256": manifest_hash,
            }
            if all_symbols_market_closed:
                prefetch_event_extra["reason"] = "all_symbols_market_closed"
            request.audit_helper.audit(
                "tool_call",
                "required_data_prefetch",
                run_id=request.run_id,
                status=prefetch_event_status,
                tool_name="required_data_prefetch",
                extra=prefetch_event_extra,
            )
        request.runlog.safe_event(
            "fetch_chain_cache",
            prefetch_event_status,
            duration_ms=int(
                (monotonic() - required_data_prefetch_started) * 1000
            ),
            data=prefetch_event_extra,
        )
        if all_symbols_market_closed:
            market_closed_skip = True
        elif snapshot_status == "failed":
            barrier_reason = "required_data_snapshot_failed"
    except Exception as exc:
        snapshot_manifest_path = None
        snapshot_status = "unavailable"
        barrier_reason = "required_data_snapshot_manifest_unavailable"
        prefetch_done = False
        request.audit_helper.audit(
            "tool_call",
            "required_data_prefetch",
            run_id=request.run_id,
            status="error",
            tool_name="required_data_prefetch",
            extra={
                "snapshot_status": snapshot_status,
                "error_type": type(exc).__name__,
                "message": str(exc),
            },
        )
        request.runlog.safe_event(
            "fetch_chain_cache",
            "error",
            duration_ms=int(
                (monotonic() - required_data_prefetch_started) * 1000
            ),
            message=str(exc),
            data={"snapshot_status": snapshot_status},
        )
    return (
        snapshot_manifest_path,
        snapshot_manifest_sha256,
        snapshot_status,
        barrier_reason,
        market_closed_skip,
        prefetch_done,
        prefetch_invocation_count,
        close_advice_required_data_plan_path,
    )


def _account_execution_exception_outcome(
    *,
    request: TickAccountExecutionRequest,
    acct: str,
    exc: Exception,
    prefetch_done: bool,
) -> AccountRunOutcome:
    reason = f"account_execution_exception:{type(exc).__name__}"
    metrics = {
        "run_id": request.run_id,
        "account": acct,
        "scheduler_ms": request.scheduler_ms,
        "pipeline_ms": None,
        "ran_scan": False,
        "ran_pipeline": False,
        "should_notify": False,
        "meaningful": False,
        "reason": reason,
        "typed_reason": reason,
        "error_code": "ACCOUNT_EXECUTION_EXCEPTION",
        "error": str(exc),
    }
    try:
        previous = json.loads(
            read_account_run_state_bytes_safely(
                base=request.base,
                run_id=request.run_id,
                account=acct,
                name="account_metrics.json",
            )
        )
        if (
            isinstance(previous, dict)
            and previous.get("run_id") == request.run_id
            and previous.get("account") == acct
        ):
            metrics = {**previous, **metrics}
    except Exception:
        pass
    safe_run_path = True
    try:
        write_account_run_state_json_safely(
            base=request.base,
            run_id=request.run_id,
            account=acct,
            name="account_metrics.json",
            payload=metrics,
        )
    except Exception:
        safe_run_path = False
    if safe_run_path:
        try:
            request.audit_helper.audit(
                "account_run",
                "account_execution_exception",
                run_id=request.run_id,
                account=acct,
                status="error",
                message=str(exc),
                extra={"exception_type": type(exc).__name__, "isolated": True},
            )
        except Exception:
            pass
    try:
        request.runlog.safe_event(
            "account_run",
            "error",
            error_code="ACCOUNT_EXECUTION_EXCEPTION",
            message=str(exc),
            data={"account": acct, "exception_type": type(exc).__name__},
        )
    except Exception:
        pass
    return AccountRunOutcome(
        result=AccountResult(
            account=acct,
            ran_scan=False,
            should_notify=False,
            decision_reason=reason,
            notification_text="",
        ),
        acct_metrics=metrics,
        prefetch_done=prefetch_done,
        ran_pipeline=False,
        scan_succeeded=False,
    )


def run_tick_account_execution(request: TickAccountExecutionRequest) -> TickAccountExecutionOutcome:
    check_fetch_control(request.deadline, request.cancelled)
    pre_account_execution_started = monotonic()
    try:
        account_ids = [normalize_account_label(item) for item in request.account_ids]
    except ValueError as exc:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_IDENTITY_INVALID",
            "tick account scope contains an invalid account label",
        ) from exc
    if len(account_ids) != len(set(account_ids)):
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_IDENTITY_DUPLICATE",
            "tick account scope contains duplicate canonical account labels",
        )
    account_count = len(account_ids)
    shared_event_prefetch_state: dict[str, object] = {}
    shared_event_prefetch_lock = Lock() if account_count > 1 else None
    (
        account_configs,
        account_config_authorities,
        account_config_errors,
        scanning_accounts,
    ) = _prepare_frozen_account_configs(request, account_ids)
    scheduled_scan_targets_by_account = _scheduled_targets(request)
    snapshot_manifest_path: Path | None = None
    prepared_manifest_paths: dict[str, Path] = {}
    prepared_manifest_sha256_by_account: dict[str, str] = {}
    prepared_option_manifest_paths: dict[str, Path] = {}
    prepared_option_manifest_sha256_by_account: dict[str, str] = {}
    prepared_option_records_by_account: dict[str, list[dict[str, Any]]] = {}
    prepared_option_unavailable_by_account: dict[str, str] = {}
    prepared_contexts: dict[str, dict[str, Any]] = {}
    snapshot_status: str | None = None
    barrier_reason: str | None = None
    market_closed_skip = False
    prefetch_done = False
    prefetch_invocation_count = 0
    snapshot_manifest_sha256: str | None = None
    close_advice_required_data_plan_path: Path | None = None
    prepared_context_metrics: list[dict[str, Any]] = []
    wheel_scope_by_account: dict[str, bool] = {
        account: False for account in account_ids
    }
    account_display_names = _resolve_experience_account_display_names(
        request, scanning_accounts, account_configs
    )

    if scanning_accounts:
        run_started_at_utc = datetime.now(timezone.utc)
        run_state_dir = run_repo.ensure_run_state_dir(request.base, request.run_id)
        fx_snapshot_sha256 = (
            seal_run_fx_snapshot(
                base=request.base, run_id=request.run_id,
                **({"deadline": request.deadline, "cancelled": request.cancelled}
                   if request.deadline is not None or request.cancelled is not None else {}),
            )[1]
            if not request.experience else None
        )
        scanning_configs = {
            str(account).strip().lower(): account_configs[
                str(account).strip().lower()
            ]
            for account in scanning_accounts
        }
        scanning_config_authorities = {
            str(account).strip().lower(): account_config_authorities[
                str(account).strip().lower()
            ]
            for account in scanning_accounts
        }
        account_state_dirs = {
            account: run_repo.ensure_run_account_state_dir(
                request.base,
                request.run_id,
                account,
            )
            for account in scanning_configs
        }
        runtime = (
            request.base_cfg.get("runtime")
            if isinstance(request.base_cfg.get("runtime"), Mapping)
            else {}
        )
        portfolio_timeout_sec = float(
            runtime.get("portfolio_timeout_sec", 60) or 60
        )
        try:
            prepared = {} if request.experience else prepare_portfolio_contexts(
                base=request.base,
                repo_root=(request.repo_root or request.base),
                run_id=request.run_id,
                account_config_authorities=scanning_config_authorities,
                account_state_dirs=account_state_dirs,
                shared_state_dir=run_state_dir,
                timeout_sec=portfolio_timeout_sec,
                smoke=request.smoke,
                fx_snapshot_sha256=fx_snapshot_sha256,
                python_executable=request.vpy,
                deadline=request.deadline,
                cancelled=request.cancelled,
            )
        except Exception as exc:
            prepared = _publish_unavailable_prepared_contexts(
                request=request,
                accounts=list(scanning_configs),
                account_config_sha256_by_account={
                    account: authority.account_config_sha256
                    for account, authority in scanning_config_authorities.items()
                },
                reason="portfolio_context_preparation_failed",
                error_type=type(exc).__name__,
            )
        with prepared_context_timing_scope(runlog=None if request.experience else request.runlog):
            invalid_prepared_accounts = _validate_prepared_portfolio_manifests(
                request=request,
                prepared=prepared,
                scanning_configs=scanning_configs,
                scanning_config_authorities=scanning_config_authorities,
                account_configs=account_configs,
                account_config_errors=account_config_errors,
                fx_snapshot_sha256=fx_snapshot_sha256,
                prepared_context_metrics=prepared_context_metrics,
                prepared_contexts=prepared_contexts,
                prepared_manifest_paths=prepared_manifest_paths,
                prepared_manifest_sha256_by_account=prepared_manifest_sha256_by_account,
            )
            if invalid_prepared_accounts:
                scanning_accounts = [
                    account
                    for account in scanning_accounts
                    if account not in invalid_prepared_accounts
                ]
                scanning_configs = {
                    account: config
                    for account, config in scanning_configs.items()
                    if account not in invalid_prepared_accounts
                }

            try:
                with prepared_context_phase("option_prepare"):
                    prepared_options = (
                        PreparedOptionPositionsBatch(
                            manifests={},
                            position_records_by_account={},
                            unavailable_by_account={},
                            observed_at_utc=datetime.now(timezone.utc).isoformat(),
                            ledger_read_count=0,
                            fx_observation_count=0,
                            fx_evidence_status="disabled",
                        )
                        if request.experience
                        else prepare_option_positions_contexts(
                            base=request.base,
                            run_id=request.run_id,
                            config_path=request.cfg_path,
                            account_configs=scanning_configs,
                            account_config_authorities={
                                account: scanning_config_authorities[account]
                                for account in scanning_configs
                            },
                            run_state_dir=run_state_dir,
                            log=lambda message: request.runlog.safe_event(
                                "prepared_option_positions_context",
                                "degraded" if str(message).startswith("[WARN]") else "info",
                                message=str(message),
                            ),
                            persist_fx_evidence=not request.smoke,
                            fx_snapshot_sha256=fx_snapshot_sha256,
                        )
                    )
            except Exception as exc:
                prepared_options = PreparedOptionPositionsBatch(
                    manifests={},
                    position_records_by_account={},
                    unavailable_by_account={
                        account: (
                            "prepared_option_context_failed:"
                            f"{type(exc).__name__}"
                        )
                        for account in scanning_configs
                    },
                    observed_at_utc=datetime.now(timezone.utc).isoformat(),
                    ledger_read_count=0,
                    fx_observation_count=0,
                    fx_evidence_status="error",
                    fx_evidence_error_count=1,
                )
            prepared_option_records_by_account = dict(
                prepared_options.position_records_by_account
            )
            prepared_option_unavailable_by_account = dict(
                prepared_options.unavailable_by_account
            )
            invalid_prepared_option_accounts = _validate_prepared_option_manifests(
                request=request,
                prepared_options=prepared_options,
                scanning_configs=scanning_configs,
                scanning_config_authorities=scanning_config_authorities,
                prepared_contexts=prepared_contexts,
                prepared_manifest_sha256_by_account=prepared_manifest_sha256_by_account,
                prepared_option_unavailable_by_account=prepared_option_unavailable_by_account,
                account_config_errors=account_config_errors,
                fx_snapshot_sha256=fx_snapshot_sha256,
                prepared_option_manifest_paths=prepared_option_manifest_paths,
                prepared_option_manifest_sha256_by_account=prepared_option_manifest_sha256_by_account,
            )

            request.runlog.safe_event(
                "prepared_option_positions_context",
                (
                    "ok"
                    if not invalid_prepared_option_accounts
                    else "degraded"
                ),
                data={
                    "accounts": sorted(scanning_configs),
                    "ready_accounts": sorted(prepared_option_manifest_paths),
                    "ledger_read_count": prepared_options.ledger_read_count,
                    "fx_observation_count": prepared_options.fx_observation_count,
                },
            )
        if prepared_options.fx_evidence_status not in {"not_attempted", "disabled"}:
            request.runlog.safe_event(
                "option_performance_fx_evidence",
                (
                    "ok"
                    if prepared_options.fx_evidence_status in {"persisted", "idempotent"}
                    else "degraded"
                ),
                data={
                    "status": prepared_options.fx_evidence_status,
                    "ledger_count": prepared_options.fx_evidence_ledger_count,
                    "inserted_count": prepared_options.fx_evidence_inserted_count,
                    "idempotent_count": prepared_options.fx_evidence_idempotent_count,
                    "error_count": prepared_options.fx_evidence_error_count,
                },
            )
        if invalid_prepared_option_accounts:
            scanning_accounts = [
                account
                for account in scanning_accounts
                if account not in invalid_prepared_option_accounts
            ]
            scanning_configs = {
                account: config
                for account, config in scanning_configs.items()
                if account not in invalid_prepared_option_accounts
            }

        for account in list(scanning_accounts):
            model = prepared_options.wheel_read_models_by_account.get(account) or {}
            wheel_scope_by_account[account] = any(
                isinstance(batch, Mapping)
                and str(batch.get("lifecycle_status") or "") == "active"
                for batch in model.get("batches") or []
            )
        scanning_accounts = [
            account
            for account in scanning_accounts
            if resolve_watchlist_config(scanning_configs[account])
            or wheel_scope_by_account[account]
        ]
        scanning_configs = {
            account: scanning_configs[account] for account in scanning_accounts
        }

        union_cfg = build_cross_account_prefetch_config(
            base_config=request.base_cfg,
            account_configs=scanning_configs,
            prepared_portfolio_contexts=prepared_contexts,
            demo_capacity=request.experience,
        )
        if not request.experience:
            union_cfg = merge_wheel_requirements_into_prefetch_config(
                base_config=request.base_cfg,
                candidate_config=union_cfg,
                account_configs=scanning_configs,
                wheel_read_models=prepared_options.wheel_read_models_by_account,
                allowed_symbols=(
                    {
                        item.strip()
                        for item in str(request.symbols_arg).split(",")
                        if item.strip()
                    }
                    if request.symbols_arg
                    else None
                ),
            )
        (
            snapshot_manifest_path,
            snapshot_manifest_sha256,
            snapshot_status,
            barrier_reason,
            market_closed_skip,
            prefetch_done,
            prefetch_invocation_count,
            close_advice_required_data_plan_path,
        ) = _prefetch_and_seal_required_data_barrier(
            request=request,
            scanning_configs=scanning_configs,
            union_cfg=union_cfg,
            run_state_dir=run_state_dir,
            run_started_at_utc=run_started_at_utc,
            prepared_option_records_by_account=prepared_option_records_by_account,
            prepared_option_unavailable_by_account=prepared_option_unavailable_by_account,
        )

    def _run_account(acct: str) -> AccountRunOutcome:
        acct = str(acct).strip().lower()
        try:
            check_fetch_control(request.deadline, request.cancelled)
            config_error = account_config_errors.get(acct)
            if config_error is not None:
                raise config_error
            return run_one_account(
                request=AccountRunRequest(
                    acct=acct,
                    base=request.base,
                    repo_root=request.repo_root,
                    account_config_authority=account_config_authorities[acct],
                    vpy=request.vpy,
                    markets_to_run=request.markets_to_run,
                    scheduler_ms=request.scheduler_ms,
                    scheduler_view=request.scheduler_view,
                    notify_decision_by_account=request.notify_decision_by_account,
                    should_run_global=request.should_run_global,
                    reason_global=request.reason_global,
                    run_id=request.run_id,
                    run_dir=request.run_dir,
                    shared_required=request.shared_required,
                    accounts_root=request.accounts_root,
                    prefetch_done=prefetch_done,
                    force_mode=request.force_mode,
                    allow_mutations=(not request.smoke and not request.experience),
                    allow_notifications=(not request.no_send and not request.experience),
                    prefetch_lock=shared_event_prefetch_lock,
                    prefetch_state=shared_event_prefetch_state,
                    scan_decision_by_account=request.scan_decision_by_account,
                    symbols_arg=request.symbols_arg,
                    required_data_snapshot_manifest=(
                        snapshot_manifest_path if acct in scanning_accounts else None
                    ),
                    prepared_portfolio_context_manifest=(
                        prepared_manifest_paths.get(acct)
                    ),
                    prepared_portfolio_context_manifest_sha256=(
                        prepared_manifest_sha256_by_account.get(acct)
                    ),
                    prepared_option_positions_context_manifest=(
                        prepared_option_manifest_paths.get(acct)
                    ),
                    prepared_option_positions_context_manifest_sha256=(
                        prepared_option_manifest_sha256_by_account.get(acct)
                    ),
                    account_config_generation_frozen=True,
                    has_wheel_scope=wheel_scope_by_account.get(acct, False),
                    required_data_snapshot_status=snapshot_status,
                    required_data_snapshot_sha256=snapshot_manifest_sha256,
                    close_advice_required_data_plan=(
                        close_advice_required_data_plan_path
                        if acct in scanning_accounts
                        else None
                    ),
                    experience=request.experience,
                    deadline=request.deadline,
                    cancelled=request.cancelled,
                    account_display_name=account_display_names.get(
                        acct,
                        "模拟账户名称不可用",
                    ),
                ),
                runlog=request.runlog,
                audit_fn=request.audit_helper.audit,
                fail_schema_validation=lambda *, stage, exc, run_id=None: request.audit_helper.fail_schema_validation(
                    stage=stage,
                    exc=exc,
                    run_id=run_id,
                ),
            )
        except AccountRunConfigError as exc:
            return _account_config_failure_outcome(
                request=request,
                account=acct,
                error=exc,
                prefetch_done=prefetch_done,
            )
        except Exception as exc:
            return _account_execution_exception_outcome(
                request=request,
                acct=acct,
                exc=exc,
                prefetch_done=prefetch_done,
            )

    ran_any_pipeline = False
    ran_pipeline_accounts: list[str] = []
    results: list[Any] = []
    account_metrics: list[dict[str, Any]] = []
    scan_outcomes: dict[str, bool | None] = {}
    record_tick_latency(
        runlog=request.runlog,
        stage="pre_account_execution",
        started=pre_account_execution_started,
    )
    account_outcomes_started = monotonic()
    if barrier_reason:
        outcomes = _terminal_barrier_outcomes(
            request=request,
            scanning_accounts={str(item).strip().lower() for item in scanning_accounts},
            barrier_reason=barrier_reason,
            snapshot_status=str(snapshot_status or "unavailable"),
            run_account_fn=_run_account,
        )
    elif market_closed_skip:
        skipped_scanning_accounts = {str(item).strip().lower() for item in scanning_accounts}
        for skipped_account in skipped_scanning_accounts:
            scheduled_scan_targets_by_account.pop(skipped_account, None)
        outcomes = _market_closed_skip_outcomes(
            request=request,
            scanning_accounts=skipped_scanning_accounts,
            snapshot_status=str(snapshot_status or "failed"),
            run_account_fn=_run_account,
        )
    else:
        outcomes = run_account_outcomes(
            account_ids=account_ids,
            max_workers=request.account_workers,
            run_account_fn=_run_account,
        )
    record_tick_latency(
        runlog=request.runlog,
        stage="account_outcomes",
        started=account_outcomes_started,
        data={"account_count": len(account_ids)},
    )
    runtime_portfolio_snapshot_shadow_tasks: list[
        RuntimePortfolioSnapshotShadowTask
    ] = []
    for outcome in outcomes:
        ran_any_pipeline = bool(ran_any_pipeline or outcome.ran_pipeline)
        account = str(outcome.result.account)
        scan_outcomes[account] = outcome.scan_succeeded
        if outcome.ran_pipeline:
            ran_pipeline_accounts.append(account)
        account_metrics.append(outcome.acct_metrics)
        results.append(outcome.result)
        if outcome.ran_pipeline and not request.experience:
            runtime_portfolio_snapshot_shadow_tasks.append(
                RuntimePortfolioSnapshotShadowTask(
                    account=account,
                    account_config_authority=account_config_authorities.get(account),
                    prepared_portfolio_manifest_path=(
                        prepared_manifest_paths.get(account)
                    ),
                    prepared_portfolio_manifest_sha256=(
                        prepared_manifest_sha256_by_account.get(account)
                    ),
                    prepared_option_manifest_path=(
                        prepared_option_manifest_paths.get(account)
                    ),
                    prepared_option_manifest_sha256=(
                        prepared_option_manifest_sha256_by_account.get(account)
                    ),
                    required_data_manifest_path=snapshot_manifest_path,
                )
            )

    return TickAccountExecutionOutcome(
        results=results,
        account_metrics=account_metrics,
        ran_any_pipeline=ran_any_pipeline,
        ran_pipeline_accounts=ran_pipeline_accounts,
        scheduled_scan_targets_by_account=scheduled_scan_targets_by_account,
        scan_outcomes=scan_outcomes,
        prefetch_invocation_count=prefetch_invocation_count,
        snapshot_status=snapshot_status,
        snapshot_manifest_sha256=snapshot_manifest_sha256,
        prepared_context_metrics=tuple(prepared_context_metrics),
        runtime_portfolio_snapshot_shadow_tasks=tuple(
            runtime_portfolio_snapshot_shadow_tasks
        ),
    )


def publish_runtime_portfolio_snapshot_shadows(
    *,
    request: TickAccountExecutionRequest,
    tasks: tuple[RuntimePortfolioSnapshotShadowTask, ...],
) -> None:
    """Publish additive runtime snapshots after notification delivery."""

    started = monotonic()
    for task in tasks:
        _publish_runtime_portfolio_snapshot_shadow(
            request=request,
            account=task.account,
            account_config_authority=task.account_config_authority,
            prepared_portfolio_manifest_path=task.prepared_portfolio_manifest_path,
            prepared_portfolio_manifest_sha256=(
                task.prepared_portfolio_manifest_sha256
            ),
            prepared_option_manifest_path=task.prepared_option_manifest_path,
            prepared_option_manifest_sha256=(
                task.prepared_option_manifest_sha256
            ),
            required_data_manifest_path=task.required_data_manifest_path,
        )
    record_tick_latency(
        runlog=request.runlog,
        stage="runtime_portfolio_snapshot_shadow",
        started=started,
        data={"task_count": len(tasks)},
    )


def _publish_runtime_portfolio_snapshot_shadow(
    *,
    request: TickAccountExecutionRequest,
    account: str,
    account_config_authority: AccountRunConfigAuthority | None,
    prepared_portfolio_manifest_path: Path | None,
    prepared_portfolio_manifest_sha256: str | None,
    prepared_option_manifest_path: Path | None,
    prepared_option_manifest_sha256: str | None,
    required_data_manifest_path: Path | None,
) -> None:
    """Publish the additive compact shadow without changing legacy results."""

    status = "data_unavailable"
    telemetry: dict[str, Any] = {"account": account}
    try:
        if account_config_authority is None:
            raise RuntimePortfolioSnapshotError(
                "RUNTIME_PORTFOLIO_SNAPSHOT_INPUT_UNAVAILABLE",
                "account config authority is unavailable",
            )
        if prepared_portfolio_manifest_path is None:
            raise RuntimePortfolioSnapshotError(
                "RUNTIME_PORTFOLIO_SNAPSHOT_INPUT_UNAVAILABLE",
                "prepared portfolio manifest is unavailable",
            )
        if prepared_option_manifest_path is None:
            raise RuntimePortfolioSnapshotError(
                "RUNTIME_PORTFOLIO_SNAPSHOT_INPUT_UNAVAILABLE",
                "prepared option manifest is unavailable",
            )
        if required_data_manifest_path is None:
            raise RuntimePortfolioSnapshotError(
                "RUNTIME_PORTFOLIO_SNAPSHOT_INPUT_UNAVAILABLE",
                "required-data manifest is unavailable",
            )
        config = load_account_run_config(
            authority=account_config_authority,
            base=request.base,
            run_id=request.run_id,
            account=account,
        )
        portfolio_receipt = load_prepared_portfolio_context_receipt(
            manifest_path=prepared_portfolio_manifest_path,
            expected_base=request.base,
            expected_run_id=request.run_id,
            expected_account=account,
            expected_account_config_sha256=(
                account_config_authority.account_config_sha256
            ),
            expected_manifest_sha256=prepared_portfolio_manifest_sha256,
            expected_runtime_config=config,
        )
        option_receipt = load_prepared_option_positions_context_receipt(
            manifest_path=prepared_option_manifest_path,
            expected_base=request.base,
            expected_run_id=request.run_id,
            expected_account=account,
            expected_account_config_sha256=(
                account_config_authority.account_config_sha256
            ),
            expected_manifest_sha256=prepared_option_manifest_sha256,
            expected_runtime_config=config,
        )
        portfolio_payload_bytes = portfolio_receipt.get("payload_bytes")
        option_payload_bytes = option_receipt.get("payload_bytes")
        if not isinstance(portfolio_payload_bytes, bytes) or not isinstance(
            option_payload_bytes,
            bytes,
        ):
            raise RuntimePortfolioSnapshotError(
                "RUNTIME_PORTFOLIO_SNAPSHOT_INPUT_UNAVAILABLE",
                "prepared owner payload is unavailable",
            )

        candidate_bundle = load_candidate_snapshot_bundle(
            base=request.base,
            run_id=request.run_id,
            account=account,
        )
        candidate_manifest = candidate_bundle["manifest"]
        candidate_manifest_bytes = read_account_run_state_bytes_safely(
            base=request.base,
            run_id=request.run_id,
            account=account,
            name=CANDIDATE_SNAPSHOT_MANIFEST_FILE,
        )
        account_dir = (
            Path(request.base).resolve()
            / "output_runs"
            / request.run_id
            / "accounts"
            / account
        )
        status_index_path = account_dir / str(
            candidate_manifest["status_index"]["relpath"]
        )
        candidate_status_index_bytes = status_index_path.read_bytes()
        owner_bytes = {
            str(row["candidate_owner"]): (
                read_account_run_state_bytes_safely(
                    base=request.base,
                    run_id=request.run_id,
                    account=account,
                    name=Path(str(row["relpath"])).name,
                )
            )
            for row in candidate_manifest["owner_snapshots"]
        }
        snapshot, reference_payloads = assemble_runtime_portfolio_snapshot(
            run_id=request.run_id,
            account=account,
            account_config_bytes=account_config_authority.canonical_bytes,
            prepared_option_manifest_bytes=option_receipt["manifest_bytes"],
            prepared_option_payload_bytes=option_payload_bytes,
            prepared_portfolio_manifest_bytes=portfolio_receipt["manifest_bytes"],
            prepared_portfolio_payload_bytes=portfolio_payload_bytes,
            required_data_manifest_bytes=Path(required_data_manifest_path).read_bytes(),
            candidate_manifest_bytes=candidate_manifest_bytes,
            candidate_status_index_bytes=candidate_status_index_bytes,
            candidate_owner_snapshot_bytes=owner_bytes,
        )
        path = publish_runtime_portfolio_snapshot(
            base=request.base,
            snapshot=snapshot,
            reference_payloads=reference_payloads,
        )
        status = str(snapshot["status"])
        telemetry.update(
            {
                "snapshot_status": status,
                "reason_count": len(snapshot["reason_codes"]),
                "content_sha256": snapshot["seal"]["content_sha256"],
                "artifact_name": path.name,
            }
        )
    except Exception as exc:
        telemetry.update(
            {
                "snapshot_status": "data_unavailable",
                "error_type": type(exc).__name__,
                "error_code": getattr(exc, "code", None),
            }
        )
    event_status = "ok" if status == "trusted" else "degraded"
    try:
        request.audit_helper.audit(
            "write",
            "runtime_portfolio_snapshot",
            run_id=request.run_id,
            account=account,
            status=("ok" if status == "trusted" else "error"),
            extra=telemetry,
        )
    except Exception:
        pass
    try:
        request.runlog.safe_event(
            "runtime_portfolio_snapshot",
            event_status,
            data=telemetry,
        )
    except Exception:
        pass


def _account_config_failure_outcome(
    *,
    request: TickAccountExecutionRequest,
    account: str,
    error: AccountRunConfigError,
    prefetch_done: bool,
) -> AccountRunOutcome:
    reason = error.reason
    metrics = {
        "run_id": request.run_id,
        "account": account,
        "scheduler_ms": request.scheduler_ms,
        "pipeline_ms": None,
        "ran_scan": False,
        "ran_pipeline": False,
        "should_notify": False,
        "meaningful": False,
        "reason": reason,
        "typed_reason": reason,
        "error_code": error.code,
        "error": str(error),
    }
    safe_run_path = True
    try:
        write_account_run_state_json_safely(
            base=request.base,
            run_id=request.run_id,
            account=account,
            name="account_metrics.json",
            payload=metrics,
        )
    except Exception:
        safe_run_path = False
    if safe_run_path:
        try:
            request.audit_helper.audit(
                "account_run",
                "account_config_authority_failure",
                run_id=request.run_id,
                account=account,
                status="error",
                message=str(error),
                extra={"error_code": error.code, "isolated": True},
            )
        except Exception:
            pass
    try:
        request.runlog.safe_event(
            "account_run",
            "error",
            error_code=error.code,
            message=str(error),
            data={"account": account, "typed_reason": reason},
        )
    except Exception:
        pass
    return AccountRunOutcome(
        result=AccountResult(
            account=account,
            ran_scan=False,
            should_notify=False,
            decision_reason=reason,
            notification_text="",
        ),
        acct_metrics=metrics,
        prefetch_done=prefetch_done,
        ran_pipeline=False,
        scan_succeeded=False,
    )


def _account_pipeline_is_required(
    *,
    request: TickAccountExecutionRequest,
    account: str,
    cfg: dict[str, Any],
) -> bool:
    should_run, reason = _resolve_account_scan_decision(
        account=account,
        scan_decision_by_account=request.scan_decision_by_account,
        should_run_global=request.should_run_global,
        reason_global=request.reason_global,
    )
    gate = decide_account_scan_gate(
        should_run=should_run,
        has_symbols=(
            (not request.markets_to_run)
            or bool(resolve_watchlist_config(cfg))
            or isinstance(cfg.get("wheel"), Mapping)
        ),
        reason=reason,
    )
    return bool(gate.get("run_pipeline"))


def _scheduled_targets(
    request: TickAccountExecutionRequest,
) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for raw_account in request.account_ids:
        account = str(raw_account).strip().lower()
        decision = request.scan_decision_by_account.get(account, {})
        scheduler = decision.get("scheduler_decision")
        if decision.get("should_run") is not False and isinstance(scheduler, Mapping):
            target = str(
                scheduler.get("scheduled_scan_target_market") or ""
            ).strip()
            out[account] = target or None
    return out


def _publish_unavailable_prepared_contexts(
    *,
    request: TickAccountExecutionRequest,
    accounts: list[str],
    account_config_sha256_by_account: Mapping[str, str],
    reason: str,
    error_type: str,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for account in sorted(accounts):
        payload = {
            "schema_version": PREPARED_PORTFOLIO_CONTEXT_SCHEMA,
            "run_id": request.run_id,
            "account": account,
            "status": "unavailable",
            "reason": reason,
            "error_type": error_type,
            "account_config_sha256": str(
                account_config_sha256_by_account.get(account) or ""
            ).strip().lower(),
        }
        manifest_bytes = (
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")
        try:
            manifest_path = write_account_run_state_bytes_once_safely(
                base=request.base,
                run_id=request.run_id,
                account=account,
                name="prepared_portfolio_context.v1.json",
                payload=manifest_bytes,
            )
        except AccountRunConfigError:
            manifest_path = (
                Path(request.base).resolve()
                / "output_runs"
                / request.run_id
                / "accounts"
                / account
                / "state"
                / "prepared_portfolio_context.v1.json"
            )
        promoted = dict(payload)
        promoted["manifest_path"] = str(manifest_path)
        promoted["manifest_sha256"] = sha256_bytes(manifest_bytes)
        out[account] = promoted
    return out


def _publish_prefetch_summary_to_accounts(
    *,
    request: TickAccountExecutionRequest,
    accounts: list[str],
    payload: dict[str, Any],
) -> None:
    persisted_payload = dict(payload)
    if "audit" in persisted_payload:
        persisted_payload["audit"] = [
            {key: value for key, value in item.items() if key != "payload"}
            for item in persisted_payload["audit"]
        ]
    for account in sorted(accounts):
        state_repo.write_account_run_state(
            request.base,
            request.run_id,
            account,
            "required_data_prefetch_summary.json",
            persisted_payload,
        )


def _is_strict_zero_int(value: Any) -> bool:
    return value is None or (type(value) is int and value == 0)


def _is_all_symbols_market_closed(
    manifest: Mapping[str, Any],
    prefetch_summary: Mapping[str, Any],
) -> bool:
    """Return True only when every planned/sealed target symbol failed strictly due to market_closed."""
    if not isinstance(manifest, Mapping) or not isinstance(prefetch_summary, Mapping):
        return False
    if str(manifest.get("status") or "").strip().lower() != "failed":
        return False

    symbols = manifest.get("symbols")
    if not isinstance(symbols, Mapping) or not symbols:
        return False
    manifest_symbols_list = [str(sym or "").strip().upper() for sym in symbols]
    if any(not sym for sym in manifest_symbols_list):
        return False
    manifest_symbols = set(manifest_symbols_list)
    if len(manifest_symbols) != len(symbols):
        return False

    summary = manifest.get("summary")
    if not isinstance(summary, Mapping):
        return False
    symbols_total = summary.get("symbols_total")
    ready_count = summary.get("ready")
    failed_count = summary.get("failed")
    if (
        type(symbols_total) is not int
        or type(ready_count) is not int
        or type(failed_count) is not int
        or symbols_total != len(symbols)
        or ready_count != 0
        or failed_count != len(symbols)
    ):
        return False

    # 2. Global plan symbol set must match manifest symbols 1:1 with zero planning gaps.
    plan = prefetch_summary.get("global_required_data_plan")
    if not isinstance(plan, Mapping):
        return False
    plan_symbols_raw = plan.get("symbols")
    if not isinstance(plan_symbols_raw, list) or not plan_symbols_raw:
        return False
    planned_symbols: list[str] = []
    for item in plan_symbols_raw:
        if not isinstance(item, Mapping):
            return False
        sym = str(item.get("symbol") or "").strip().upper()
        if not sym:
            return False
        fetch_plan = item.get("fetch_plan")
        if isinstance(fetch_plan, Mapping) and fetch_plan.get("failed_planning_scopes"):
            return False
        planned_symbols.append(sym)
    if len(planned_symbols) != len(set(planned_symbols)) or set(planned_symbols) != manifest_symbols:
        return False
    if plan.get("planning_complete") is not None and plan.get("planning_complete") is not True:
        return False
    if plan.get("discovery_complete") is not None and plan.get("discovery_complete") is not True:
        return False

    # 3. Every manifest entry must be failed/market_closed/RequiredDataFetchError with no contradicting detail.
    for entry in symbols.values():
        if not isinstance(entry, Mapping):
            return False
        if str(entry.get("status") or "").strip().lower() != "failed":
            return False
        if str(entry.get("reason") or "").strip().lower() != "market_closed":
            return False
        if str(entry.get("error_type") or "").strip() != "RequiredDataFetchError":
            return False
        if str(entry.get("detail") or "").strip():
            return False

    # 4. Prefetch summary must show zero successes, zero skips, zero budget truncation, zero rate limits.
    if bool(prefetch_summary.get("budget_triggered")):
        return False
    if not _is_strict_zero_int(prefetch_summary.get("fetched_ok")):
        return False
    if not _is_strict_zero_int(prefetch_summary.get("skipped")):
        return False
    if not _is_strict_zero_int(prefetch_summary.get("skipped_count")):
        return False
    if prefetch_summary.get("opend_rate_limit_items"):
        return False
    if prefetch_summary.get("opend_rate_limit_classes"):
        return False

    # 5a. Cross-check coordinator symbol_items (prefetch_summary["symbols"]) if present.
    summary_symbols = prefetch_summary.get("symbols")
    if summary_symbols:
        if not isinstance(summary_symbols, list):
            return False
        seen_summary_symbols: list[str] = []
        for item in summary_symbols:
            if not isinstance(item, Mapping):
                return False
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym or sym not in manifest_symbols:
                return False
            if str(item.get("status") or "").strip().lower() != "error":
                return False
            seen_summary_symbols.append(sym)
        if len(seen_summary_symbols) != len(set(seen_summary_symbols)) or set(seen_summary_symbols) != manifest_symbols:
            return False

    # 5b. Cross-check coordinator results (dict[str, str] in production; Mapping value defensively supported).
    summary_results = prefetch_summary.get("results")
    if summary_results:
        if not isinstance(summary_results, Mapping):
            return False
        seen_result_symbols: list[str] = []
        for raw_sym, val in summary_results.items():
            sym = str(raw_sym or "").strip().upper()
            if not sym or sym not in manifest_symbols:
                return False
            if isinstance(val, str):
                if val.strip().lower() != "market_closed":
                    return False
            elif isinstance(val, Mapping):
                msg = str(val.get("message") or val.get("reason") or "").strip().lower()
                err_code = str(val.get("error_code") or "").strip().lower()
                if msg != "market_closed" or err_code not in {"", "market_closed"}:
                    return False
            else:
                return False
            seen_result_symbols.append(sym)
        if len(seen_result_symbols) != len(set(seen_result_symbols)) or set(seen_result_symbols) != manifest_symbols:
            return False

    # 5c. Mandatory authoritative audit evidence with structured underlier_observation proof.
    audit_items = prefetch_summary.get("audit")
    if not isinstance(audit_items, list) or len(audit_items) != len(manifest_symbols):
        return False
    seen_audit_symbols: set[str] = set()
    for item in audit_items:
        if not isinstance(item, Mapping):
            return False
        raw_sym = str(item.get("symbol") or "").strip()
        if not raw_sym or raw_sym == "*":
            return False
        sym = raw_sym.upper()
        if sym not in manifest_symbols or sym in seen_audit_symbols:
            return False
        if item.get("ok") is not False:
            return False
        if str(item.get("status") or "").strip().lower() != "error":
            return False
        if str(item.get("message") or "").strip().lower() != "market_closed":
            return False
        if str(item.get("error_code") or "").strip().lower() not in {"", "market_closed"}:
            return False
        if str(item.get("error_type") or "").strip() not in {"", "RequiredDataFetchError"}:
            return False
        provider_payload = item.get("payload")
        if not isinstance(provider_payload, Mapping):
            return False
        meta = provider_payload.get("meta")
        if not isinstance(meta, Mapping):
            return False
        if str(meta.get("status") or "").strip().lower() != "error":
            return False
        if str(meta.get("source_outcome") or "").strip().lower() != "not_attempted":
            return False
        if str(meta.get("reason_code") or "").strip().lower() != "market_closed":
            return False
        if str(meta.get("error_code") or "").strip().lower() != "market_closed":
            return False
        underlier_obs = meta.get("underlier_observation")
        if not isinstance(underlier_obs, Mapping):
            return False
        if str(underlier_obs.get("status") or "").strip().lower() != "market_closed":
            return False
        if str(underlier_obs.get("reason_code") or "").strip().lower() != "market_closed":
            return False
        seen_audit_symbols.add(sym)

    return seen_audit_symbols == manifest_symbols


def _market_closed_skip_outcomes(
    *,
    request: TickAccountExecutionRequest,
    scanning_accounts: set[str],
    snapshot_status: str,
    run_account_fn: Callable[[str], AccountRunOutcome],
) -> list[AccountRunOutcome]:
    outcomes: list[AccountRunOutcome] = []
    for raw_account in request.account_ids:
        account = str(raw_account).strip().lower()
        if account not in scanning_accounts:
            outcomes.append(run_account_fn(account))
            continue
        metrics = {
            "run_id": request.run_id,
            "account": account,
            "scheduler_ms": request.scheduler_ms,
            "pipeline_ms": None,
            "ran_scan": False,
            "ran_pipeline": False,
            "should_notify": False,
            "meaningful": False,
            "reason": "market_closed",
            "typed_reason": "market_closed",
            "scan_outcome": "market_closed_skipped",
            "snapshot_status": snapshot_status,
        }
        try:
            state_repo.write_account_run_state(
                request.base,
                request.run_id,
                account,
                "account_metrics.json",
                metrics,
            )
        except Exception as exc:
            try:
                request.audit_helper.audit(
                    "write",
                    "account_metrics_write_failed",
                    run_id=request.run_id,
                    account=account,
                    status="degraded",
                    message=str(exc),
                    extra={"error_type": type(exc).__name__},
                    shared_only=True,
                )
            except Exception:
                pass
            try:
                request.runlog.safe_event(
                    "account_run",
                    "degraded",
                    error_code="ACCOUNT_METRICS_WRITE_FAILED",
                    message=str(exc),
                    data={"run_id": request.run_id, "account": account},
                )
            except Exception:
                pass
        outcomes.append(
            AccountRunOutcome(
                result=AccountResult(
                    account=account,
                    ran_scan=False,
                    should_notify=False,
                    decision_reason="market_closed",
                    notification_text="",
                ),
                acct_metrics=metrics,
                prefetch_done=True,
                ran_pipeline=False,
                scan_succeeded=None,
            )
        )
    return outcomes


def _terminal_barrier_outcomes(
    *,
    request: TickAccountExecutionRequest,
    scanning_accounts: set[str],
    barrier_reason: str,
    snapshot_status: str,
    run_account_fn: Callable[[str], AccountRunOutcome],
) -> list[AccountRunOutcome]:
    outcomes: list[AccountRunOutcome] = []
    notify_decisions = {
        key: value
        for key, value in (request.notify_decision_by_account or {}).items()
        if value is not None
    }
    for raw_account in request.account_ids:
        account = str(raw_account).strip().lower()
        if account not in scanning_accounts:
            outcomes.append(run_account_fn(account))
            continue
        should_notify = bool(
            decide_should_notify(
                account=account,
                notify_decision_by_account=notify_decisions,
                scheduler_decision=request.scheduler_view,
            )
        )
        metrics = {
            "run_id": request.run_id,
            "account": account,
            "scheduler_ms": request.scheduler_ms,
            "pipeline_ms": None,
            "ran_scan": False,
            "ran_pipeline": False,
            "should_notify": should_notify,
            "meaningful": False,
            "reason": barrier_reason,
            "typed_reason": barrier_reason,
            "snapshot_status": snapshot_status,
        }
        try:
            state_repo.write_account_run_state(
                request.base,
                request.run_id,
                account,
                "account_metrics.json",
                metrics,
            )
        except Exception as exc:
            try:
                request.audit_helper.audit(
                    "write",
                    "account_metrics_write_failed",
                    run_id=request.run_id,
                    account=account,
                    status="degraded",
                    message=str(exc),
                    extra={"error_type": type(exc).__name__},
                    shared_only=True,
                )
            except Exception:
                pass
            try:
                request.runlog.safe_event(
                    "account_run",
                    "degraded",
                    error_code="ACCOUNT_METRICS_WRITE_FAILED",
                    message=str(exc),
                    data={"run_id": request.run_id, "account": account},
                )
            except Exception:
                pass
        outcomes.append(
            AccountRunOutcome(
                result=AccountResult(
                    account=account,
                    ran_scan=False,
                    should_notify=should_notify,
                    decision_reason=barrier_reason,
                    notification_text="",
                ),
                acct_metrics=metrics,
                prefetch_done=(barrier_reason == "required_data_snapshot_failed"),
                ran_pipeline=False,
                scan_succeeded=False,
            )
        )
    return outcomes
