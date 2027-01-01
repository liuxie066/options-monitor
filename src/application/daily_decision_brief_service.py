from __future__ import annotations

import logging
import math
import json
import os
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from domain.domain.daily_decision_brief import (
    DAILY_DECISION_BRIEF_SCHEMA_VERSION,
    build_daily_brief_candidate_identity,
    normalize_daily_decision_brief,
)
from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.close_advice import (
    select_close_advice_notification_rows,
)
from domain.domain.position_risk_alerts import (
    highest_severity_from_row,
    parse_position_risk_alerts,
)
from domain.domain.engine import (
    EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
    EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
)
from domain.domain.risk_capacity import compute_sell_call_share_capacity, compute_sell_put_cash_capacity
from domain.domain.cash_occupancy import project_cash_occupancy
from domain.domain.cash_secured_utils import (
    cash_secured_unavailable_for_cash_snapshot,
)
from domain.domain.symbol_identity import canonical_symbol, symbol_market
from domain.domain.vol_estimators import (
    evaluate_atm_iv_direction,
    synthesize_vol_regime_state,
)
from domain.storage import paths
from src.application.atm_iv_history import load_atm_iv_observations

_LOGGER = logging.getLogger(__name__)
from src.application.required_data_blobs import (
    RequiredDataBlobError,
    load_required_data_scan_blob_provider_meta,
)
from src.application.multi_tick_audit import daily_brief_checkpoint, daily_brief_phase
from src.application.scan_scheduler import next_daily_brief_fixed_report
from src.application.scheduled_market_calendar import scheduled_market_day_status
from src.application.portfolio_context_service import cash_snapshot_is_usable
from src.application.cash_totals import sum_by_currency_to_cny
from src.infrastructure.exchange_rates import project_exchange_rate_snapshot
from src.application.strategy_scan_failures import (
    ARTIFACT_NAME as STRATEGY_FAILURE_ARTIFACT_NAME,
    FAILURE_REASON as STRATEGY_FAILURE_REASON,
    read_strategy_scan_failures,
)
from src.application.multi_tick.misc import AccountResult
from src.application.opend_symbol_outputs import SUCCESS_EMPTY_REASON_CODES
from src.application.source_receipts import (
    sha256_bytes,
)
from src.application.prepared_portfolio_context import (
    PreparedPortfolioContextError,
    load_prepared_portfolio_context,
)
from src.application.opening_candidate_snapshot import (
    OpeningCandidateSnapshotError,
    candidate_universe_summary,
    ranked_opening_candidate_decisions,
    ranked_opening_candidates,
    validate_opening_candidate_snapshot,
)
from src.application.wheel.candidate_snapshot import (
    WHEEL_CANDIDATE_SNAPSHOT_FILE,
    WheelCandidateSnapshotError,
    validate_wheel_candidate_snapshot,
)
from src.application.candidate_snapshot_contract import required_data_coverage_fields
from src.application.candidate_snapshot_manifest import (
    CandidateSnapshotManifestError,
    load_candidate_snapshot_bundle,
)
from src.application.position_advice_history import attach_close_changes
from src.application.close_advice_report_manifest import (
    normalize_close_advice_report_value,
    read_close_advice_report_snapshot,
)
from src.application.ledger.api import (
    build_position_risk_context, read_position_query_ledger,
    validate_option_positions_context_account,
    open_trade_reconciliation_evidence_repo, resolve_position_ledger_sqlite_path,
)
_MARKET_TIMEZONES = {"US": "America/New_York", "HK": "Asia/Hong_Kong", "CN": "Asia/Shanghai"}


def _pending_attribution_for_brief(*, base: Path, config: Mapping[str, Any],
                                   account: str, market: str, now_ms: int,
                                   capacity_observation: Mapping[str, Any] | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """Re-evaluate ledger fills using the same read-only arbiter as Control."""
    try:
        from src.application.trades.attribution import build_trade_attribution_view
        from src.application.ledger.api import read_trade_attribution_snapshot, trade_attribution_facts_from_events
        from src.application.wheel.candidate_snapshot import load_wheel_scan_recommendation_evidence

        ledger_path = resolve_position_ledger_sqlite_path(base=base, cfg=dict(config))
        if not ledger_path.exists():
            return [], "ledger_missing"
        repo = open_trade_reconciliation_evidence_repo(ledger_path)
        snapshot = read_trade_attribution_snapshot(repo, account=account, market=market.lower())
        account_facts = trade_attribution_facts_from_events(snapshot["trade_events"], account=account)
        wheel_scan_evidence = load_wheel_scan_recommendation_evidence(
            runtime_root=base, account=account, market=market.lower(), facts=account_facts,
        )
        view = build_trade_attribution_view(snapshot, config=config, account=account, market=market.lower(),
            now_ms=now_ms, capacity_observation=capacity_observation,
            wheel_scan_evidence=wheel_scan_evidence, _account_facts=account_facts)
        pending = [row for row in view["rows"] if row["status"] in {"pending", "conflict"}
                   and row["contracts_open"] > 0]
        pending.sort(key=lambda row: (row["event_time_ms"], row["open_event_id"]))
        return [{"execution_key": row["execution_key"], "symbol": row["contract_key"]["underlying_symbol"],
                 "option_type": row["contract_key"]["option_type"], "strike": row["contract_key"]["strike"],
                 "expiration": row["contract_key"]["expiration_ymd"], "status": row["status"],
                 **{key: row.get(key) for key in ("reason_codes", "rules_enabled", "selected_candidate_id")}}
                for row in pending], None
    except Exception as exc:
        return [], type(exc).__name__


@daily_brief_phase("assemble", operation="assemble_daily_decision_brief")
def assemble_daily_decision_brief(
    *,
    base: Path,
    run_id: str,
    account: str,
    market: str,
    scheduler_decision: Mapping[str, Any] | None,
    account_result: AccountResult | Mapping[str, Any],
    pipeline_succeeded: bool,
    config: Mapping[str, Any] | None,
    now_utc: datetime | None = None,
    opening_candidate_snapshot: Mapping[str, Any] | None = None,
    candidate_snapshot_unavailable_reason: str | None = None,
) -> dict[str, Any]:
    """Assemble a market brief, checking run positions against the ledger before publication."""

    checkpoint_started = monotonic()
    base_path = Path(base).resolve()
    run_id_norm = str(run_id or "").strip()
    account_norm = str(account or "").strip().lower()
    market_norm = str(market or "").strip().upper()
    if not run_id_norm or not account_norm or not market_norm:
        raise ValueError("run_id, account, and market are required")

    config_map = dict(config or {})
    scheduler = dict(scheduler_decision or {})
    effective_now = _coerce_utc(now_utc)
    market_tz = ZoneInfo(_market_timezone(config_map, market_norm))
    now_market = effective_now.astimezone(market_tz)
    market_date = now_market.date().isoformat()
    valid_until = _valid_until_utc(config_map, market_norm, now_market)
    run_account_dir = paths.run_account_dir(base_path, run_id_norm, account_norm)
    state_dir = paths.run_account_state_dir(base_path, run_id_norm, account_norm)
    strategy_failure_path = run_account_dir / STRATEGY_FAILURE_ARTIFACT_NAME

    data_gaps: list[dict[str, Any]] = []
    source_artifacts: list[dict[str, Any]] = []
    daily_brief_checkpoint("assemble", operation="setup", started=checkpoint_started)
    checkpoint_started = monotonic()

    candidate_bundle: dict[str, Any] | None = None
    candidate_bundle_unavailable_reason: str | None = None
    try:
        candidate_bundle = load_candidate_snapshot_bundle(
            base=base_path,
            run_id=run_id_norm,
            account=account_norm,
        )
    except CandidateSnapshotManifestError as exc:
        candidate_bundle_unavailable_reason = (
            str(candidate_snapshot_unavailable_reason or "").strip()
            or "candidate_snapshot_manifest_unavailable"
        )
        data_gaps.append(
            {
                "scope": "source",
                "kind": "candidate_snapshot_manifest",
                "reason": candidate_bundle_unavailable_reason,
                "error_type": type(exc).__name__,
            }
        )

    bundle_owners: dict[str, dict[str, Any]] = {}
    strategy_status_index: dict[str, Any] = {}
    expected_owner_modes: dict[str, set[str]] = {
        "opening": set(),
        "wheel": set(),
    }
    if candidate_bundle is not None:
        manifest = dict(candidate_bundle["manifest"])
        strategy_status_index = dict(candidate_bundle["status_index"])
        bundle_owners = {
            str(owner): dict(snapshot)
            for owner, snapshot in dict(candidate_bundle["owners"]).items()
        }
        for item in strategy_status_index.get("items") or []:
            if (
                isinstance(item, Mapping)
                and str(item.get("market") or "").strip().upper() == market_norm
            ):
                owner = str(item.get("candidate_owner") or "").strip().lower()
                if owner in expected_owner_modes:
                    expected_owner_modes[owner].add(
                        str(item.get("strategy_mode") or "").strip().lower()
                    )
        source_artifacts.extend(
            (
                {
                    "kind": "candidate_snapshot_manifest",
                    "path": f"state/{manifest['schema_version']}.json",
                    "row_count": len(manifest.get("owner_snapshots") or []),
                    "content_sha256": manifest.get("content_sha256"),
                },
                {
                    "kind": "strategy_scan_status_index",
                    "path": manifest["status_index"]["relpath"],
                    "row_count": len(strategy_status_index.get("items") or []),
                    "content_sha256": strategy_status_index.get("content_sha256"),
                },
            )
        )
        manifest_opening = bundle_owners.get("opening")
        if opening_candidate_snapshot is not None:
            try:
                validate_opening_candidate_snapshot(
                    opening_candidate_snapshot,
                    expected_run_id=run_id_norm,
                    expected_account=account_norm,
                    require_current_contract=True,
                )
                if (
                    manifest_opening is None
                    or opening_candidate_snapshot.get("content_sha256")
                    != manifest_opening.get("content_sha256")
                ):
                    raise OpeningCandidateSnapshotError(
                        "opening candidate handoff does not match terminal manifest"
                    )
            except OpeningCandidateSnapshotError as exc:
                candidate_bundle_unavailable_reason = (
                    "candidate_snapshot_handoff_mismatch"
                )
                data_gaps.append(
                    {
                        "scope": "source",
                        "kind": "opening_candidate_snapshot_handoff",
                        "reason": "candidate_snapshot_handoff_mismatch",
                        "error_type": type(exc).__name__,
                    }
                )
                strategy_status_index = {}
                bundle_owners = {}
                expected_owner_modes = {
                    "opening": set(),
                    "wheel": set(),
                }
                candidate_bundle = None

    opening_applicable = bool(expected_owner_modes["opening"])
    wheel_applicable = bool(expected_owner_modes["wheel"])

    (
        put_rows,
        put_available,
        call_rows,
        call_available,
        _accepted_candidate_snapshot,
    ) = (
        _project_opening_candidate_families(
            market=market_norm,
            source_artifacts=source_artifacts,
            data_gaps=data_gaps,
            validated_snapshot=bundle_owners.get("opening"),
            not_applicable=(candidate_bundle is not None and not opening_applicable),
            applicable_modes=expected_owner_modes["opening"],
        )
    )
    wheel_batches, wheel_rows, wheel_available = _load_wheel_snapshot_family(
        run_id=run_id_norm,
        account=account_norm,
        market=market_norm,
        source_artifacts=source_artifacts,
        data_gaps=data_gaps,
        snapshot=bundle_owners.get("wheel"),
        unavailable_reason=candidate_bundle_unavailable_reason,
        not_applicable=(candidate_bundle is not None and not wheel_applicable),
    )
    call_rows = _apply_shared_covered_call_allocations(
        call_rows,
        snapshot=bundle_owners.get("wheel") if wheel_applicable else None,
        account=account_norm,
        required_symbols={
            canonical_symbol(item.get("symbol"))
            for item in strategy_status_index.get("items") or []
            if isinstance(item, Mapping)
            and item.get("account") == account_norm
            and item.get("market") == market_norm
            and item.get("candidate_owner") == "wheel"
            and item.get("status") != "not_applicable"
        },
    )
    daily_brief_checkpoint(
        "assemble", operation="candidate_sources", started=checkpoint_started,
    )
    checkpoint_started = monotonic()
    close_enabled = bool((config_map.get("close_advice") or {}).get("enabled", False))
    core_risk_manifest_exists = False
    if not close_enabled:
        manifest_file = run_account_dir / "close_advice.manifest.json"
        if manifest_file.is_file():
            try:
                manifest_payload = json.loads(manifest_file.read_text(encoding="utf-8"))
                core_risk_manifest_exists = bool(
                    isinstance(manifest_payload, Mapping)
                    and manifest_payload.get("core_risk_only") is True
                )
            except Exception:
                core_risk_manifest_exists = False
    if close_enabled or core_risk_manifest_exists:
        close_rows, close_available = _load_close_advice(
            path=run_account_dir / "close_advice.csv",
            run_account_dir=run_account_dir,
            market=market_norm,
            account=account_norm,
            run_id=run_id_norm,
            source_artifacts=source_artifacts,
            data_gaps=data_gaps,
        )
    else:
        close_rows, close_available = [], False
        source_artifacts.append({"kind": "close_advice", "path": "close_advice.csv",
                                 "status": "disabled", "row_count": 0})
    daily_brief_checkpoint(
        "assemble", operation="close_advice_rows", started=checkpoint_started,
    )
    checkpoint_started = monotonic()

    indexed_strategy_statuses = _append_strategy_status_gaps(
        strategy_status_index,
        run_id=run_id_norm,
        account=account_norm,
        market=market_norm,
        data_gaps=data_gaps,
    )
    indexed_expected_families = {
        str(item.get("strategy_family") or "").strip().lower()
        for item in indexed_strategy_statuses
        if item.get("status") != "not_applicable"
    }
    indexed_completed_families = {
        str(item.get("strategy_family") or "").strip().lower()
        for item in indexed_strategy_statuses
        if str(item.get("status") or "").strip().lower() == "completed"
    }
    if "sell_put" in indexed_expected_families:
        put_available = "sell_put" in indexed_completed_families
    if "covered_call" in indexed_expected_families:
        call_available = "covered_call" in indexed_completed_families

    put_rows = _dedupe_rows(put_rows, family="sell_put")
    call_rows = _dedupe_rows(call_rows, family="covered_call")
    wheel_rows = _dedupe_rows(wheel_rows, family="wheel")
    put_rows, call_rows, wheel_rows = _enrich_candidate_families_vol_status_readonly(
        base_path=base_path,
        run_id=run_id_norm,
        market=market_norm,
        market_date=market_date,
        put_rows=put_rows,
        call_rows=call_rows,
        wheel_rows=wheel_rows,
    )
    close_rows = _dedupe_close_rows(close_rows)
    actionable_close_rows = select_close_advice_notification_rows(
        close_rows,
        max_items_per_account=0,
    )
    actionable_close_row_ids = {id(row) for row in actionable_close_rows}
    attach_close_changes(actionable_close_rows, base=base_path, account=account_norm,
                         market=market_norm, market_date=market_date)
    _load_strategy_step_failures(
        failure_path=strategy_failure_path, run_account_dir=run_account_dir,
        account=account_norm, run_id=run_id_norm, market=market_norm,
        strategy_statuses=indexed_strategy_statuses, data_gaps=data_gaps,
    )
    # Sealed Brief sources stay complete; display quotas belong to the shared selector.
    selected_puts = put_rows
    selected_calls = call_rows
    selected_wheel = wheel_rows
    daily_brief_checkpoint(
        "assemble", operation="row_dedupe", started=checkpoint_started,
    )
    checkpoint_started = monotonic()
    actions: list[dict[str, Any]] = []
    candidate_payloads: dict[str, list[dict[str, Any]]] = {
        "sell_put": [],
        "covered_call": [],
    }
    if wheel_applicable or wheel_batches:
        candidate_payloads["wheel"] = []
    positions: list[dict[str, Any]] = []
    capacity: dict[str, Any] = {}
    required_context_missing = 0
    required_context_rows = 0

    put_capacity_rows: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for rank, row in enumerate(selected_puts, start=1):
        cap = _sell_put_capacity(row)
        event_risk = _candidate_event_risk(
            row,
            family="sell_put",
            market_date=market_date,
        )
        _append_candidate_earnings_context_gap(
            row,
            family="sell_put",
            data_gaps=data_gaps,
        )
        required_context_rows += 1
        if cap is None:
            required_context_missing += 1
            data_gaps.append(_row_gap(row, "sell_put", "cash_capacity_unavailable"))
        put_capacity_rows.append((row, cap))
        candidate_payloads["sell_put"].append(
            _candidate_view(row, family="sell_put", rank=rank, capacity=cap, event_risk=event_risk)
        )
        if cap is not None:
            actions.append(
                _candidate_action(
                    row,
                    family="sell_put",
                    account=account_norm,
                    rank=rank,
                    capacity=cap,
                    event_risk=event_risk,
                )
            )
    if put_capacity_rows:
        first_known = next((item for _row, item in put_capacity_rows if item is not None), None)
        if first_known is not None:
            capacity["sell_put"] = first_known
    _attach_non_earnings_alternatives(candidate_payloads["sell_put"])

    call_capacity_rows: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for rank, row in enumerate(selected_calls, start=1):
        cap = _covered_call_capacity(row)
        event_risk = _candidate_event_risk(
            row,
            family="covered_call",
            market_date=market_date,
        )
        _append_candidate_earnings_context_gap(
            row,
            family="covered_call",
            data_gaps=data_gaps,
        )
        required_context_rows += 1
        if cap is None:
            required_context_missing += 1
            data_gaps.append(_row_gap(row, "covered_call", "share_capacity_unavailable"))
        call_capacity_rows.append((row, cap))
        candidate_payloads["covered_call"].append(
            _candidate_view(
                row,
                family="covered_call",
                rank=rank,
                capacity=cap,
                event_risk=event_risk,
            )
        )
        if cap is not None and int(cap.get("contracts_available") or 0) >= 1:
            actions.append(
                _candidate_action(
                    row,
                    family="covered_call",
                    account=account_norm,
                    rank=rank,
                    capacity=cap,
                    event_risk=event_risk,
                )
            )
    _attach_non_earnings_alternatives(candidate_payloads["covered_call"])
    if call_capacity_rows:
        first_known = next((item for _row, item in call_capacity_rows if item is not None), None)
        if first_known is not None:
            capacity["covered_call"] = first_known

    for rank, row in enumerate(selected_wheel, start=1):
        cap = _wheel_capacity(row)
        event_risk = _candidate_event_risk(
            row,
            family="wheel",
            market_date=market_date,
        )
        candidate_payloads.setdefault("wheel", []).append(
            _candidate_view(
                row,
                family="wheel",
                rank=rank,
                capacity=cap,
                event_risk=event_risk,
            )
        )
        if cap["contracts_available"] >= 1:
            actions.append(
                _candidate_action(
                    row,
                    family="wheel",
                    account=account_norm,
                    rank=rank,
                    capacity=cap,
                    event_risk=event_risk,
                )
            )

    for row in close_rows:
        notification_eligible = id(row) in actionable_close_row_ids
        positions.append(
            _position_view(
                row,
                notification_eligible=notification_eligible,
                close_actionable=id(row) in actionable_close_row_ids,
            )
        )
    for row in actionable_close_rows:
        actions.append(_close_action(row, account=account_norm))
    daily_brief_checkpoint(
        "assemble", operation="actions_positions", started=checkpoint_started,
    )
    checkpoint_started = monotonic()

    portfolio_context = _load_portfolio_context(
        base=base_path,
        run_id=run_id_norm,
        account=account_norm,
        state_dir=state_dir,
        run_account_dir=run_account_dir,
        source_artifacts=source_artifacts,
        data_gaps=data_gaps,
    )
    option_positions_context = _load_json_artifact(
        path=state_dir / "option_positions_context.json",
        run_account_dir=run_account_dir,
        source_kind="option_positions_context",
        source_artifacts=source_artifacts,
        data_gaps=data_gaps,
        required=True,
    )
    display_fx_context = _display_exchange_rates(option_positions_context, portfolio_context)
    option_positions_context = _brief_position_context(
        base=base_path, config=config_map, account=account_norm, context=option_positions_context,
    )
    funds, cash_total_reliable = _build_funds(
        display_fx_context=display_fx_context,
        portfolio_context=portfolio_context,
        option_positions_context=option_positions_context,
        data_gaps=data_gaps,
        runtime_root=base_path,
        account=account_norm,
    )

    metrics = _load_json_artifact(
        path=state_dir / "account_metrics.json",
        run_account_dir=run_account_dir,
        source_kind="account_metrics",
        source_artifacts=source_artifacts,
        data_gaps=data_gaps,
        required=False,
    )
    prefetch = _load_json_artifact(
        path=state_dir / "required_data_prefetch_summary.json",
        run_account_dir=run_account_dir,
        source_kind="required_data_prefetch_summary",
        source_artifacts=source_artifacts,
        data_gaps=data_gaps,
        required=False,
    )
    _append_prefetch_gaps(prefetch, market=market_norm, data_gaps=data_gaps)
    daily_brief_checkpoint(
        "assemble", operation="contexts", started=checkpoint_started,
    )
    checkpoint_started = monotonic()

    rejections = {
        "schema_version": "opening_candidate_rejection_summary.v1",
        "available": False,
        "source": "opening_candidate_snapshot",
        "account": account_norm,
        "run_id": run_id_norm,
        "market": market_norm,
        "accepted_count": len(put_rows) + len(call_rows),
        "total_rejected": 0,
        "top_categories": [],
        "risk_alerts": [],
    }
    if strategy_failure_path.exists():
        source_artifacts.append(
            {
                "kind": "strategy_scan_failures",
                "path": _source_path(run_account_dir, strategy_failure_path),
                "row_count": _count_jsonl_rows(strategy_failure_path),
            }
        )

    result_view = _account_result_view(account_result)
    pipeline_failed = not bool(pipeline_succeeded)
    all_decision_sources_unavailable = not any(
        (
            put_available,
            call_available,
            wheel_available,
            close_available,
        )
    )
    all_required_context_unavailable = (
        required_context_rows > 0
        and required_context_missing == required_context_rows
        and not close_rows
    )

    blockers: list[str] = []
    if pipeline_failed:
        blockers.append(result_view["decision_reason"] or "account_scan_not_completed")
    elif not result_view["ran_scan"]:
        blockers.append(result_view["decision_reason"] or "account_scan_not_run")
    if all_decision_sources_unavailable:
        blockers.append("all_structured_decision_sources_unavailable")
    indexed_candidate_sources_failed = bool(
        indexed_expected_families and not indexed_completed_families
    )
    if indexed_candidate_sources_failed:
        blockers.append("candidate_strategy_execution_failed")
    if all_required_context_unavailable:
        blockers.append("all_required_account_capacity_sources_unavailable")
    if not cash_total_reliable:
        blockers.append("cash_total_unavailable")
    if blockers:
        actionability = "blocked"
        status = "blocked"
        actions.insert(0, _blocked_action(account_norm, market_norm, blockers))
    else:
        in_run_window = scheduler.get("in_run_window")
        if in_run_window is False or effective_now >= valid_until:
            actionability = "planning_only"
        else:
            actionability = "live_actionable"
        status = "degraded" if data_gaps else "ready"

    generated_at = effective_now.isoformat()
    data_as_of = _latest_as_of(
        metrics,
        prefetch,
        portfolio_context,
        option_positions_context,
        fallback=effective_now,
    ).isoformat()
    candidate_index = (
        _build_candidate_index(
            account=account_norm,
            market=market_norm,
            market_date=market_date,
            ranked_puts=put_rows,
            ranked_calls=call_rows,
            wheel_rows=wheel_rows,
            data_gaps=data_gaps,
        )
        if actionability == "live_actionable"
        else []
    )
    if actionability != "blocked":
        status = "degraded" if data_gaps else "ready"
    deduped_actions = _dedupe_actions(actions)
    events = _candidate_events(deduped_actions)
    deduped_data_gaps = _dedupe_gaps(data_gaps)
    strategy_summary = _strategy_summary(
        actionability=actionability,
        blockers=blockers,
        actions=deduped_actions,
        candidates=candidate_payloads,
        data_gaps=deduped_data_gaps,
    )
    daily_brief_checkpoint(
        "assemble", operation="status_summary", started=checkpoint_started,
    )
    checkpoint_started = monotonic()

    attribution_pending, attribution_read_error = _pending_attribution_for_brief(
        base=base_path, config=config_map, account=account_norm, market=market_norm,
        now_ms=int(effective_now.timestamp() * 1000),
        capacity_observation={"portfolio": portfolio_context} if portfolio_context else None,
    )
    daily_brief_checkpoint(
        "assemble", operation="attribution", started=checkpoint_started,
    )
    checkpoint_started = monotonic()
    from src.application.account_config import account_decision_scope

    brief_payload = {
        "decision_scope": account_decision_scope(dict(config_map), account=account_norm),
        "schema_version": DAILY_DECISION_BRIEF_SCHEMA_VERSION,
        "attribution_pending": attribution_pending,
        "attribution_read_error": attribution_read_error,
        "market": market_norm,
        "market_trading_date": market_date,
        "account": account_norm,
        "revision": 0,
        "run_id": run_id_norm,
        "generated_at_utc": generated_at,
        "data_as_of_utc": data_as_of,
        "valid_until_utc": valid_until.isoformat(),
        "next_fixed_report_at_utc": next_daily_brief_fixed_report(
            schedule_cfg=dict(config_map.get("schedule") or {}), now_utc=effective_now,
        ),
        "status": status,
        "actionability": actionability,
        "strategy_summary": strategy_summary,
        "actions": deduped_actions,
        "positions": positions,
        "capacity": capacity,
        "funds": funds,
        "candidates": candidate_payloads,
        "candidate_index": candidate_index,
        "rejections": _json_safe(rejections),
        "events": events,
        "data_gaps": deduped_data_gaps,
        "source_artifacts": _dedupe_source_artifacts(source_artifacts),
    }
    if wheel_applicable or wheel_batches:
        brief_payload["wheel_batches"] = wheel_batches
    daily_brief_checkpoint(
        "assemble", operation="payload", started=checkpoint_started,
    )
    checkpoint_started = monotonic()
    from domain.domain.macro_event_risk import evaluate_macro_risk
    from src.application.macro_calendar import load_macro_calendar

    try:
        calendar = load_macro_calendar()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        calendar = {}
    macro = evaluate_macro_risk(
        calendar=calendar, now_utc=effective_now, market=market_norm,
        market_trading_date=market_date, option_positions_context=option_positions_context,
        portfolio_context=portfolio_context, funds=funds, close_rows=close_rows,
        candidates=candidate_payloads, config=config_map.get("macro_events"),
    )
    coverage = macro["portfolio_exposure"]["assignment_coverage"]
    display_fx, _, _ = display_fx_context
    rates = display_fx.get("rates") or {}
    notional = coverage.get("near_expiry_put_notional_by_currency")
    coverage["near_expiry_put_notional_cny"] = (
        sum_by_currency_to_cny(notional, usdcny_exchange_rate=_number(rates.get("USDCNY")),
                               cny_per_hkd_exchange_rate=_number(rates.get("HKDCNY")))
        if isinstance(notional, Mapping) else None
    )
    # Query and replay renderers may only have the persisted brief.
    daily_cfg = (config_map.get("notifications") or {}).get("daily_brief") or {}
    if candidate_payloads["sell_put"] and "csp_max_loss_nav_warning_threshold" in daily_cfg:
        brief_payload["csp_max_loss_nav_warning_threshold"] = daily_cfg["csp_max_loss_nav_warning_threshold"]
    brief_payload["macro_risk_context"] = macro
    normalized_brief = normalize_daily_decision_brief(brief_payload)
    daily_brief_checkpoint(
        "assemble", operation="normalize", started=checkpoint_started,
    )
    return normalized_brief


def daily_brief_scan_is_reliable(*, brief: Mapping[str, Any], pipeline_succeeded: bool) -> bool:
    """A completed pipeline still needs consumable account/market source facts."""
    return bool(
        pipeline_succeeded
        and brief.get("status") in {"ready", "degraded"}
        and brief.get("actionability") != "blocked"
    )


def assemble_daily_decision_briefs(
    *,
    base: Path,
    run_id: str,
    account: str,
    markets_to_run: list[str] | tuple[str, ...],
    scheduler_decision: Mapping[str, Any] | None,
    account_result: AccountResult | Mapping[str, Any],
    pipeline_succeeded: bool,
    config: Mapping[str, Any] | None,
    now_utc: datetime | None = None,
    opening_candidate_snapshot: Mapping[str, Any] | None = None,
    candidate_snapshot_unavailable_reason: str | None = None,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for raw_market in markets_to_run:
        market = str(raw_market or "").strip().upper()
        if not market or market in out:
            continue
        out[market] = assemble_daily_decision_brief(
            base=base,
            run_id=run_id,
            account=account,
            market=market,
            scheduler_decision=scheduler_decision,
            account_result=account_result,
            pipeline_succeeded=pipeline_succeeded,
            config=config,
            now_utc=now_utc,
            opening_candidate_snapshot=opening_candidate_snapshot,
            candidate_snapshot_unavailable_reason=(
                candidate_snapshot_unavailable_reason
            ),
        )
    return out


def _project_opening_candidate_families(
    *,
    market: str,
    source_artifacts: list[dict[str, Any]],
    data_gaps: list[dict[str, Any]],
    validated_snapshot: dict[str, Any] | None,
    not_applicable: bool = False,
    applicable_modes: set[str] | None = None,
) -> tuple[
    list[dict[str, Any]],
    bool,
    list[dict[str, Any]],
    bool,
    dict[str, Any] | None,
]:
    if not_applicable:
        return [], False, [], False, None
    modes = set(applicable_modes or ())
    # The bundle loader validates the opening contract and its dependency files.
    if validated_snapshot is None:
        gap_modes = modes or {"put", "call"}
        for mode, family in (("put", "sell_put"), ("call", "covered_call")):
            if mode not in gap_modes:
                continue
            data_gaps.append(
                {
                    "scope": "strategy",
                    "strategy_family": family,
                    "reason": "opening_candidate_snapshot_unavailable",
                    "error_type": OpeningCandidateSnapshotError.__name__,
                }
            )
        return [], False, [], False, None
    if str(validated_snapshot.get("market") or "").upper() != market:
        gap_modes = modes or {"put", "call"}
        for mode, family in (("put", "sell_put"), ("call", "covered_call")):
            if mode not in gap_modes:
                continue
            data_gaps.append(
                {
                    "scope": "strategy",
                    "strategy_family": family,
                    "reason": "opening_candidate_snapshot_market_mismatch",
                }
            )
        return [], False, [], False, None

    source_artifacts.append(
        {
            "kind": "opening_candidate_snapshot",
            "path": "state/opening_candidate_snapshot.json",
            "row_count": len(
                validated_snapshot.get("ranked_candidates") or []
            ),
            "content_sha256": validated_snapshot.get("content_sha256"),
        }
    )
    result_by_mode = {
        str(item.get("strategy_mode") or ""): dict(item)
        for item in validated_snapshot.get("strategy_results") or []
        if isinstance(item, Mapping)
    }
    rows_by_mode: dict[str, list[dict[str, Any]]] = {"put": [], "call": []}
    for item in ranked_opening_candidates(validated_snapshot, copy_facts=False):
        mode = str(item.get("strategy_mode") or "")
        if mode not in rows_by_mode:
            continue
        row = _json_safe(dict(item.get("facts") or {}))
        if _row_market(row) != market:
            continue
        row["candidate_id"] = item.get("candidate_id")
        row["ranking"] = dict(item.get("ranking") or {})
        row["_opening_snapshot_rank"] = item.get("rank")
        row["_source_path"] = "state/opening_candidate_snapshot.json"
        row["_source_row"] = item.get("rank")
        rows_by_mode[mode].append(row)

    universe = candidate_universe_summary(validated_snapshot)
    partial_modes: set[str] = set()
    for affected in universe.get("affected_scopes") or []:
        if not isinstance(affected, Mapping):
            continue
        mode = str(affected.get("strategy_mode") or "")
        family = {"put": "sell_put", "call": "covered_call"}.get(mode)
        if family is None:
            continue
        partial_modes.add(mode)
        data_gaps.append(
            {
                "scope": affected.get("scope", "strategy"),
                "direction": mode,
                "candidate_owner": "opening",
                **{key: affected[key] for key in ("contract_symbol", "expiration", "rv_reason") if affected.get(key)},
                "strategy_family": family,
                "symbol": str(affected.get("symbol") or ""),
                "severity": "warning",
                "actionable": False,
                "reason": "opening_candidate_strategy_partial_data",
                "reason_code": affected.get("reason_code"),
                **({"required_data_coverage": affected["required_data_coverage"]}
                   if affected.get("required_data_coverage") else {}),
            }
        )

    available: dict[str, bool] = {}
    for mode, family in (("put", "sell_put"), ("call", "covered_call")):
        if modes and mode not in modes:
            available[mode] = False
            continue
        status = str(result_by_mode.get(mode, {}).get("strategy_status") or "")
        if status == "partial_data" and mode not in partial_modes:
            data_gaps.append(
                {
                    "scope": "strategy",
                    "strategy_family": family,
                    "severity": "warning",
                    "actionable": False,
                    "reason": "opening_candidate_strategy_partial_data",
                }
            )
        available[mode] = bool(rows_by_mode[mode]) or status in {
            "candidates_found",
            "no_candidate",
            "partial_data",
        }
        if not available[mode]:
            data_gaps.append(
                {
                    "scope": "strategy",
                    "strategy_family": family,
                    "reason": "opening_candidate_strategy_data_unavailable",
                }
            )
    return (
        rows_by_mode["put"],
        available["put"],
        rows_by_mode["call"],
        available["call"],
        validated_snapshot,
    )


def _load_wheel_snapshot_family(
    *,
    run_id: str,
    account: str,
    market: str,
    source_artifacts: list[dict[str, Any]],
    data_gaps: list[dict[str, Any]],
    snapshot: Mapping[str, Any] | None = None,
    unavailable_reason: str | None = None,
    not_applicable: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    if not_applicable:
        return [], [], False
    try:
        if snapshot is None:
            raise WheelCandidateSnapshotError(
                unavailable_reason or "Wheel snapshot is not manifest-bound"
            )
        validate_wheel_candidate_snapshot(
            snapshot,
            expected_run_id=run_id,
            expected_account=account,
        )
    except WheelCandidateSnapshotError as exc:
        data_gaps.append(
            {
                "scope": "strategy",
                "strategy_family": "wheel",
                "reason": "wheel_snapshot_unavailable",
                "error_type": type(exc).__name__,
            }
        )
        return [], [], False
    snapshot_market = str(snapshot.get("market") or "").strip().upper()
    if snapshot_market and snapshot_market != market:
        data_gaps.append(
            {
                "scope": "strategy",
                "strategy_family": "wheel",
                "reason": "wheel_snapshot_market_mismatch",
            }
        )
        return [], [], False

    batch_views: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    snapshot_rows = (
        snapshot.get("wheel_branches")
        or snapshot.get("branches")
        or snapshot.get("batches")
        or []
    )
    for source_row, raw in enumerate(snapshot_rows, start=1):
        batch = _json_safe(dict(raw))
        symbol = canonical_symbol(batch.get("symbol"))
        if not symbol or symbol_market(symbol) != market:
            continue
        lot_id = _text(batch.get("stock_lot_id"))
        branch_id = _text(batch.get("wheel_branch_id")) or lot_id
        direction = _text(batch.get("direction") or "call").lower()
        gap_scope = {"scope": "strategy", "strategy_family": "wheel", "symbol": symbol,
                     "candidate_owner": "wheel", "direction": direction, "wheel_branch_id": branch_id}
        evidence_reason = batch.get("candidate_evidence_reason")
        evidence_gap = evidence_reason if evidence_reason in {"partial_data", "data_unavailable", "wheel_candidate_data_unavailable"} else None
        if batch.get("candidate_status") in {"failed", "unavailable", "incomplete"} or batch.get("reason_code") == "partial_data" or evidence_reason in {"partial_data", "data_unavailable", "wheel_candidate_data_unavailable"}:
            data_gaps.append({**gap_scope, "reason": evidence_gap or batch.get("reason_code") or "wheel_scan_failed"})
        final = batch.get("final_candidate")
        final = dict(final) if isinstance(final, Mapping) else None
        observation_candidate = next((
            dict(item) for item in batch.get("raw_candidates") or []
            if isinstance(item, Mapping) and item.get("settlement_status") == "pending_confirmation"
        ), None) if final is None and batch.get("reason_code") == "option_close_settlement_pending" else None
        price_available = bool(final and (_number(final.get("sell_limit")) or 0) > 0
            and _parse_datetime(final.get("quote_observed_at_utc")) is not None)
        if final is not None and not price_available:
            batch["reason_codes"] = sorted(set(batch.get("reason_codes") or []) | {"wheel_suggested_price_unavailable"})
            data_gaps.append({**gap_scope, "reason": "wheel_suggested_price_unavailable",
                              "contract_symbol": final.get("contract_symbol"), "expiration": final.get("expiration")})
        view = {
            "account": _text(batch.get("account")).lower(),
            "position_lot_id": lot_id,
            "wheel_branch_id": branch_id,
            "direction": direction,
            "symbol": symbol,
            "shares_remaining": batch.get("shares_remaining"),
            "broker": _text(batch.get("broker")),
            "assignment_price": batch.get("assignment_price"),
            "assigned_at_ms": batch.get("assigned_at_ms"),
            "has_final_candidate": final is not None,
            "observation_candidate": observation_candidate,
            "remaining_contracts": int(batch.get("remaining_contracts") or 0),
            "principal_anchor": batch.get("principal_anchor"),
            "currency": _text((final or {}).get("currency") or batch.get("currency")).upper(),
            "lifecycle_status": _text(batch.get("lifecycle_status")),
            "status": _text(batch.get("phase") or batch.get("candidate_status")),
            "phase": _text(batch.get("phase")),
            **({"candidate_diagnostics": batch["candidate_diagnostics"]}
               if "candidate_diagnostics" in batch else {}),
            **({"candidate_evidence_reason": evidence_reason} if evidence_reason else {}),
            "reason_code": _text(batch.get("reason_code")) or None,
            "reason_codes": list(batch.get("reason_codes") or []),
            "recommended_contracts": int(batch.get("granted_contracts") or 0) if price_available else 0,
            "coverage": dict(batch.get("coverage") or {}),
            "active_option_contracts": list(batch.get("active_option_contracts") or []),
            **{key: (final or {}).get(key) for key in ("sell_limit", "price_tick", "bid", "ask",
                "quote_update_time", "quote_observed_at_utc", "multiplier", "fee_basis", "granted_contracts")},
            "expiration": _text(
                (final or {}).get("expiration")
                or (final or {}).get("expiration_ymd")
            ),
            "strike": (final or {}).get("strike"),
            "candidate_call_net_premium": (final or {}).get(
                "candidate_call_net_premium"
            ),
            "candidate_put_net_premium": (final or {}).get(
                "candidate_put_net_premium"
            ),
            "annualized_net_premium_return": (
                _number(final.get("annualized_net_premium_return"))
                if final is not None and direction == "call"
                else None
            ),
            "annualized_net_return_on_cash_basis": (
                _number(final.get("annualized_net_return_on_cash_basis"))
                if final is not None and direction == "put"
                else None
            ),
            "replenishment_cash_remainder": (final or {}).get(
                "replenishment_cash_remainder"
            ),
            "projected_lifecycle_net_pnl_if_called": (final or {}).get(
                "projected_lifecycle_net_pnl_if_called"
            ),
            "projected_lifecycle_pnl_scope": (final or {}).get(
                "projected_lifecycle_pnl_scope"
            ),
            **required_data_coverage_fields(batch),
            **required_data_coverage_fields({**(final or {}), "option_type": direction}),
        }
        batch_views.append(view)
        if final is None or not price_available:
            continue
        candidates.append(
            {
                **final,
                "symbol": symbol,
                "position_lot_id": lot_id,
                "stock_lot_id": lot_id,
                "wheel_branch_id": branch_id,
                "direction": direction,
                "option_type": direction,
                "expiration": _text(
                    final.get("expiration") or final.get("expiration_ymd")
                ),
                "granted_contracts": int(batch.get("granted_contracts") or 0),
                "candidate_snapshot_hash": snapshot.get("snapshot_hash"),
                "_source_path": f"state/{WHEEL_CANDIDATE_SNAPSHOT_FILE}",
                "_source_row": source_row,
            }
        )
    source_artifacts.append(
        {
            "kind": "wheel_candidate_snapshot",
            "path": f"state/{WHEEL_CANDIDATE_SNAPSHOT_FILE}",
            "row_count": len(batch_views),
            "opening_status": snapshot.get("opening_status"),
            "content_sha256": snapshot.get("content_sha256"),
        }
    )
    return batch_views, candidates, True


def _apply_shared_covered_call_allocations(
    rows: list[dict[str, Any]],
    *,
    snapshot: Mapping[str, Any] | None,
    account: str,
    required_symbols: set[str],
) -> list[dict[str, Any]]:
    grants: dict[str, list[Mapping[str, Any]]] = {}
    for allocation in (snapshot or {}).get("capacity_allocations") or []:
        if not isinstance(allocation, Mapping):
            continue
        if str(allocation.get("strategy_family") or "") != "covered_call":
            continue
        if str(allocation.get("account") or "").strip().lower() != account:
            continue
        symbol = canonical_symbol(allocation.get("symbol"))
        if symbol:
            grants.setdefault(symbol, []).append(allocation)
    out: list[dict[str, Any]] = []
    for row in rows:
        symbol = canonical_symbol(row.get("symbol"))
        if symbol in required_symbols:
            matches = grants.get(symbol, [])
            out.append(
                {
                    **row,
                    "shared_coverage_allocation": (
                        dict(matches[0]) if len(matches) == 1 else None
                    ),
                }
            )
        else:
            out.append(row)
    return out


def _load_close_advice(
    *,
    path: Path,
    run_account_dir: Path,
    market: str,
    account: str,
    run_id: str,
    source_artifacts: list[dict[str, Any]],
    data_gaps: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    if not path.exists():
        data_gaps.append({"scope": "strategy", "strategy_family": "close_advice", "reason": "source_artifact_missing"})
        return [], False
    snapshot = read_close_advice_report_snapshot(
        csv_path=path,
        desired_market=market,
        account=account,
        expected_run_id=run_id,
        expected_quote_mode="frozen_snapshot",
    )
    manifest = snapshot["validation"]
    if not manifest.get("ok"):
        reason = str(
            manifest.get("reason") or "close_advice_manifest_invalid"
        )
        data_gaps.append(
            {
                "scope": "source",
                "strategy_family": "close_advice",
                "path": _source_path(run_account_dir, path),
                "reason": reason,
            }
        )
        source_artifacts.append(
            {
                "kind": "close_advice",
                "path": _source_path(run_account_dir, path),
                "row_count": 0,
                "status": "invalid",
                "reason": reason,
            }
        )
        return [], False
    try:
        frame = pd.read_csv(BytesIO(snapshot["csv_bytes"]))
    except pd.errors.EmptyDataError:
        source_artifacts.append(
            {"kind": "close_advice", "path": _source_path(run_account_dir, path), "row_count": 0}
        )
        return [], True
    except (OSError, pd.errors.ParserError, UnicodeError) as exc:
        data_gaps.append(
            {
                "scope": "source",
                "strategy_family": "close_advice",
                "path": _source_path(run_account_dir, path),
                "reason": "csv_unavailable",
                "error_type": type(exc).__name__,
            }
        )
        return [], False

    rows: list[dict[str, Any]] = []
    for source_row, raw in enumerate(frame.to_dict("records"), start=1):
        row = _json_safe(dict(raw))
        if _text(row.get("account")).lower() != account:
            reason = "close_advice_report_account_row_mismatch"
            data_gaps.append(
                {
                    "scope": "source",
                    "strategy_family": "close_advice",
                    "path": _source_path(run_account_dir, path),
                    "reason": reason,
                }
            )
            source_artifacts.append(
                {
                    "kind": "close_advice",
                    "path": _source_path(run_account_dir, path),
                    "row_count": 0,
                    "status": "invalid",
                    "reason": reason,
                }
            )
            return [], False
        if _row_market(row) != market:
            continue
        roll_raw = row.get("roll_advice")
        if roll_raw not in (None, ""):
            try:
                roll = json.loads(roll_raw)
                if not isinstance(roll, dict):
                    raise ValueError("roll_advice must be an object")
                row["roll_advice"] = roll
            except (TypeError, ValueError):
                row.pop("roll_advice", None)
                data_gaps.append({"scope": "position", "strategy_family": "roll_advice",
                    "position_lot_id": row.get("position_lot_id"), "reason": "roll_advice_invalid"})
        else:
            row.pop("roll_advice", None)
        coverage_raw = row.get("required_data_coverage")
        if coverage_raw not in (None, ""):
            try:
                row["required_data_coverage"] = normalize_close_advice_report_value("required_data_coverage", coverage_raw)
                if row.get("ranking_complete") not in (None, ""):
                    row["ranking_complete"] = normalize_close_advice_report_value("ranking_complete", row["ranking_complete"])
                # A held position can have unavailable quote coverage. Candidate
                # membership is checked by its owner, not this position projection.
                row.update(required_data_coverage_fields({**row, "expiration": None}))
            except (TypeError, ValueError):
                data_gaps.append({"scope": "position", "strategy_family": "close_advice",
                    "position_lot_id": row.get("position_lot_id"), "reason": "required_data_coverage_invalid"})
                return [], False
        else:
            row.pop("required_data_coverage", None)
        row["_source_path"] = _source_path(run_account_dir, path)
        row["_source_row"] = source_row
        rows.append(row)
    source_artifacts.append(
        {"kind": "close_advice", "path": _source_path(run_account_dir, path), "row_count": len(rows)}
    )
    return rows, True


def _load_json_artifact(
    *,
    path: Path,
    run_account_dir: Path,
    source_kind: str,
    source_artifacts: list[dict[str, Any]],
    data_gaps: list[dict[str, Any]],
    required: bool,
) -> dict[str, Any]:
    if not path.exists():
        if required:
            data_gaps.append({"scope": "source", "kind": source_kind, "reason": "source_artifact_missing"})
        return {}
    try:
        import json

        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        data_gaps.append(
            {
                "scope": "source",
                "kind": source_kind,
                "path": _source_path(run_account_dir, path),
                "reason": "json_unavailable",
                "error_type": type(exc).__name__,
            }
        )
        return {}
    if not isinstance(raw, dict):
        data_gaps.append(
            {
                "scope": "source",
                "kind": source_kind,
                "path": _source_path(run_account_dir, path),
                "reason": "json_not_object",
            }
        )
        return {}
    source_artifacts.append({"kind": source_kind, "path": _source_path(run_account_dir, path), "row_count": 1})
    return _json_safe(raw)


def _load_portfolio_context(
    *,
    base: Path,
    run_id: str,
    account: str,
    state_dir: Path,
    run_account_dir: Path,
    source_artifacts: list[dict[str, Any]],
    data_gaps: list[dict[str, Any]],
) -> dict[str, Any]:
    """Load the immutable prepared portfolio generation when one exists."""

    manifest_path = state_dir / "prepared_portfolio_context.v1.json"
    if not manifest_path.exists():
        return _load_json_artifact(
            path=state_dir / "portfolio_context.json",
            run_account_dir=run_account_dir,
            source_kind="portfolio_context",
            source_artifacts=source_artifacts,
            data_gaps=data_gaps,
            required=True,
        )

    try:
        manifest_bytes = manifest_path.read_bytes()
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        if not isinstance(manifest, Mapping):
            raise PreparedPortfolioContextError(
                "prepared portfolio manifest must be an object"
            )
        account_config_path = state_dir / "config.override.json"
        account_config_bytes = account_config_path.read_bytes()
        account_config = json.loads(account_config_bytes.decode("utf-8"))
        if not isinstance(account_config, Mapping):
            raise PreparedPortfolioContextError(
                "prepared portfolio account config must be an object"
            )
        account_config_sha256 = str(
            manifest.get("account_config_sha256") or ""
        ).strip().lower()
        if not account_config_sha256 or sha256_bytes(account_config_bytes) != account_config_sha256:
            raise PreparedPortfolioContextError(
                "prepared portfolio account config hash mismatch"
            )
        context = load_prepared_portfolio_context(
            manifest_path=manifest_path,
            expected_base=base,
            expected_run_id=run_id,
            expected_account=account,
            expected_account_config_sha256=account_config_sha256,
            expected_manifest_sha256=sha256_bytes(manifest_bytes),
            expected_runtime_config=account_config,
        )
        if context is None and isinstance(manifest.get("cash_snapshot"), dict):
            snapshot = manifest["cash_snapshot"]
            if snapshot.get("status") in {"unknown", "stale"}:
                context = {"cash_snapshot": snapshot}
                data_gaps.append({"scope": "source", "kind": "portfolio_context",
                    "path": _source_path(run_account_dir, manifest_path),
                    "reason": "prepared_portfolio_context_unavailable"})
        if not isinstance(context, dict):
            raise PreparedPortfolioContextError(
                "prepared portfolio context is unavailable"
            )
    except (
        OSError,
        UnicodeError,
        ValueError,
        TypeError,
        PreparedPortfolioContextError,
    ) as exc:
        data_gaps.append(
            {
                "scope": "source",
                "kind": "portfolio_context",
                "path": _source_path(run_account_dir, manifest_path),
                "reason": "prepared_portfolio_context_unavailable",
                "error_type": type(exc).__name__,
            }
        )
        return {}

    source_artifacts.append(
        {
            "kind": "prepared_portfolio_context",
            "path": _source_path(run_account_dir, manifest_path),
            "row_count": 1,
        }
    )
    return _json_safe(context)


def _load_strategy_step_failures(
    *,
    failure_path: Path,
    run_account_dir: Path,
    account: str,
    run_id: str,
    market: str,
    strategy_statuses: list[dict[str, Any]],
    data_gaps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row_number, row in enumerate(read_strategy_scan_failures(failure_path), start=1):
        if (
            _text(row.get("account")).lower() != account
            or _text(row.get("run_id")) != run_id
            or _text(row.get("reason")).lower() != STRATEGY_FAILURE_REASON
            or _row_market(row) != market
        ):
            continue
        family = _strategy_family_from_failure(row)
        symbol = canonical_symbol(row.get("symbol")) or _text(row.get("symbol")).upper()
        statuses = [item for item in strategy_statuses
                    if item.get("symbol") == symbol and item.get("strategy_family") == family
                    and item.get("status") == "failed"]
        if len(statuses) != 1:
            continue
        status = statuses[0]
        identity = (family, symbol)
        if not family or identity in seen:
            continue
        seen.add(identity)
        failure = {
            "scope": "strategy",
            **{key: status[key] for key in ("candidate_owner", "direction") if status.get(key)},
            "strategy_family": family,
            "symbol": symbol,
            "reason": STRATEGY_FAILURE_REASON,
            "error_type": _text(row.get("error_type")) or "StrategyStepError",
            "source": {
                "path": _source_path(run_account_dir, failure_path),
                "row": row_number,
            },
        }
        failures.append(failure)
        data_gaps.append(failure)
    return failures


def _strategy_family_from_failure(row: Mapping[str, Any]) -> str:
    value = _text(row.get("strategy_family")).lower()
    if value in {"sell_call", "covered_call"}:
        return "covered_call"
    if value in {"combo_yield", "yield_enhancement"}:
        return "combo_yield"
    if value == "sell_put":
        return "sell_put"
    return ""


def _brief_position_context(
    *, base: Path, config: dict[str, Any], account: str, context: dict[str, Any],
) -> dict[str, Any]:
    # Legacy artifacts have no decision version. Never upgrade an unavailable scan.
    if context.get("decision_snapshot_status") != "trusted" or (
        "decision_state_fingerprint" not in context and not context.get("context_source")
    ):
        return context

    from src.application.account_config import resolve_account_broker

    try:
        broker = resolve_account_broker(config, account=account)
        validate_option_positions_context_account(context, account=account, broker=broker)
        _, snapshots = read_position_query_ledger(base=base, cfg=config, accounts=[account])
        snapshot = snapshots[account]
        fingerprint = snapshot.get("decision_state_fingerprint")
        if (snapshot.get("snapshot_status") != "trusted" or not fingerprint
                or snapshot.get("normalized_account") != account):
            raise ValueError("untrusted brief position snapshot")
        if fingerprint == context.get("decision_state_fingerprint"):
            return context
        from src.application.assignment_cash_reserve_bridge import log_cash_position_snapshot_mismatch

        log_cash_position_snapshot_mismatch(
            _LOGGER,
            consumer="daily_decision_brief_service",
            account=account,
            drift_source="ledger",
            sub_reason="brief_position_snapshot_fingerprint_drifted",
            expected_fp=context.get("decision_state_fingerprint"),
            observed_fp=fingerprint,
        )
        # Never pair a refreshed ledger position snapshot with an older frozen cash snapshot.
        return {
            "decision_snapshot_status": "snapshot_mismatch",
            "cash_position_snapshot_mismatch": True,
            "snapshot_mismatch_reason": "cash_position_snapshot_mismatch",
            "stale_decision_state_fingerprint": context.get("decision_state_fingerprint"),
            "current_decision_state_fingerprint": fingerprint,
            "exchange_rates": context.get("exchange_rates"),
        }
    except Exception:
        # Keep the run FX evidence for cash, but expose no stale collateral or pending amounts.
        return {
            "decision_snapshot_status": "snapshot_unavailable",
            "exchange_rates": context.get("exchange_rates"),
        }


def _layered_cash_matches_fallback(
    native_cash: Mapping[str, float] | None,
    aggregate_cash: Mapping[str, float] | None,
    fallback_cash: Mapping[str, float] | None,
) -> bool:
    if native_cash is None or aggregate_cash is None or fallback_cash is None:
        return False
    from decimal import Decimal

    all_ccys = set(native_cash) | set(aggregate_cash) | set(fallback_cash)
    for ccy in all_ccys:
        layered = Decimal(str(native_cash.get(ccy, 0.0))) + Decimal(str(aggregate_cash.get(ccy, 0.0)))
        fallback = Decimal(str(fallback_cash.get(ccy, 0.0)))
        if abs(layered - fallback) > Decimal("1e-6"):
            return False
    return True


def _sum_layered_cash_to_cny(
    *,
    native_cash: Mapping[str, float] | None,
    aggregate_cash: Mapping[str, float] | None,
    fallback_cash: Mapping[str, float] | None,
    usdcny_rate: float | None,
    cny_per_hkd_rate: float | None,
) -> float | None:
    if _layered_cash_matches_fallback(native_cash, aggregate_cash, fallback_cash):
        native_cny = sum_by_currency_to_cny(
            native_cash or {},
            usdcny_exchange_rate=usdcny_rate,
            cny_per_hkd_exchange_rate=cny_per_hkd_rate,
        )
        agg_cny = sum_by_currency_to_cny(
            aggregate_cash or {},
            usdcny_exchange_rate=usdcny_rate,
            cny_per_hkd_exchange_rate=cny_per_hkd_rate,
        )
        if native_cny is None or agg_cny is None:
            return None
        from decimal import Decimal

        return float(Decimal(str(native_cny)) + Decimal(str(agg_cny)))
    return sum_by_currency_to_cny(
        fallback_cash or {},
        usdcny_exchange_rate=usdcny_rate,
        cny_per_hkd_exchange_rate=cny_per_hkd_rate,
    )


def _build_funds(
    *,
    portfolio_context: Mapping[str, Any],
    option_positions_context: Mapping[str, Any],
    data_gaps: list[dict[str, Any]],
    display_fx_context: tuple[dict[str, Any], bool, str] | None = None,
    runtime_root: Path | None = None,
    account: str | None = None,
) -> tuple[dict[str, Any], bool]:
    from decimal import Decimal
    from src.application.assignment_cash_reserve_bridge import (
        log_cash_position_snapshot_mismatch,
        verify_current_futu_reserves_readonly,
    )
    from src.application.portfolio_context_service import (
        assignment_cash_reserve_is_usable,
        withdrawal_reserve_is_usable,
    )

    effective_cash = _currency_amounts(portfolio_context.get("cash_by_currency"))
    cash_total = _currency_amounts(portfolio_context.get("cash_gross_by_currency", portfolio_context.get("cash_by_currency")))
    cash_native = _currency_amounts(portfolio_context.get("cash_native_by_currency"))
    cash_native_effective = _currency_amounts(portfolio_context.get("cash_native_effective_by_currency"))
    cash_aggregate_total = _currency_amounts(portfolio_context.get("cash_aggregate_total_by_display_currency"))
    cash_power = _currency_amounts(portfolio_context.get("cash_power_by_currency"))
    withdrawal_usable = withdrawal_reserve_is_usable(portfolio_context)
    assignment_usable = assignment_cash_reserve_is_usable(portfolio_context)
    portfolio_as_of = _parse_datetime(portfolio_context.get("cash_source_observed_at"))
    cash_total_reliable = cash_snapshot_is_usable(portfolio_context)
    if not cash_total_reliable:
        data_gaps.append(
            {
                "scope": "funds",
                "kind": "cash_total",
                "reason": "portfolio_cash_unavailable",
            }
        )

    snapshot_mismatch = (
        option_positions_context.get("decision_snapshot_status") == "snapshot_mismatch"
        or bool(option_positions_context.get("cash_position_snapshot_mismatch"))
    )
    account_label = (
        str(account or "").strip().lower()
        or (
            str((option_positions_context.get("filters") or {}).get("account") or "").strip().lower()
            if isinstance(option_positions_context.get("filters"), Mapping)
            else ""
        )
        or str(option_positions_context.get("account") or "").strip().lower()
        or (
            str((portfolio_context.get("filters") or {}).get("account") or "").strip().lower()
            if isinstance(portfolio_context.get("filters"), Mapping)
            else ""
        )
        or str(portfolio_context.get("account") or "").strip().lower()
        or (
            str((portfolio_context.get("assignment_cash_reserve") or {}).get("account") or "").strip().lower()
            if isinstance(portfolio_context.get("assignment_cash_reserve"), Mapping)
            else ""
        )
    ) or None

    # Verify independent reserve stores & live ledger (mode=ro) against frozen portfolio_context.
    # Caller's live runtime_root ALWAYS takes precedence over frozen reserve_runtime_root.
    if (
        not snapshot_mismatch
        and portfolio_context.get("portfolio_source_name") == "futu"
        and account_label
    ):
        effective_root = (
            runtime_root
            if runtime_root is not None
            else portfolio_context.get("reserve_runtime_root")
        )
        if effective_root is not None:
            try:
                verify_current_futu_reserves_readonly(
                    account=account_label,
                    context=portfolio_context,
                    runtime_root=effective_root,
                    decision_state_fingerprint=option_positions_context.get("decision_state_fingerprint"),
                )
            except Exception as exc:
                log_cash_position_snapshot_mismatch(
                    _LOGGER,
                    consumer="daily_decision_brief_service",
                    account=account_label,
                    exc=exc,
                    expected_fp=option_positions_context.get("decision_state_fingerprint"),
                )
                snapshot_mismatch = True

    asgn_reserve = portfolio_context.get("assignment_cash_reserve")
    assigned_by_ccy = (
        _currency_amounts(asgn_reserve.get("reserved_by_currency"))
        if isinstance(asgn_reserve, Mapping) and assignment_usable and not snapshot_mismatch
        else None
    )
    assigned_blocked = (
        tuple(asgn_reserve.get("blocked_currencies") or ())
        if isinstance(asgn_reserve, Mapping) and assignment_usable and not snapshot_mismatch
        else ()
    )
    assigned_unavail_reason = (
        None
        if assignment_usable
        else str((asgn_reserve or {}).get("reason") or "assignment_cash_reserve_unavailable")
    )

    secured_base = None if snapshot_mismatch else _currency_amounts(option_positions_context.get("cash_secured_total_by_ccy"))
    secured: dict[str, float] | None = dict(secured_base) if secured_base is not None else None
    if secured is not None and assigned_by_ccy:
        for ccy, amt in assigned_by_ccy.items():
            secured[ccy] = float(Decimal(str(secured.get(ccy, 0.0))) + Decimal(str(amt)))
    option_as_of = None if snapshot_mismatch else _parse_datetime(option_positions_context.get("as_of_utc"))
    unavailable = None if snapshot_mismatch else cash_secured_unavailable_for_cash_snapshot(
        dict(option_positions_context), dict(portfolio_context)
    )
    ledger = option_positions_context.get("ledger")
    unavailable_reliable = (not snapshot_mismatch) and (
        unavailable is None or (isinstance(unavailable, Mapping) and not unavailable)
    )
    ledger_reliable = (not snapshot_mismatch) and (
        ledger is None or (isinstance(ledger, Mapping) and not bool(ledger.get("fail_closed")))
    )
    secured_source_reliable = (
        (not snapshot_mismatch)
        and secured is not None
        and option_as_of is not None
        and ledger_reliable
    )
    unavailable_by_ccy = {} if snapshot_mismatch else option_positions_context.get("cash_secured_unavailable_by_ccy")
    as_of_values = [item for item in (portfolio_as_of, option_as_of) if item is not None]
    occupancy_ledger_error = (
        "cash_position_snapshot_mismatch"
        if snapshot_mismatch
        else (
            None
            if secured_source_reliable
            else (
                "option_positions_as_of_missing"
                if option_as_of is None
                else ("option_position_ledger_unavailable" if not ledger_reliable else "option_cash_secured_unavailable")
            )
        )
    )
    occupancy = project_cash_occupancy(
        account=account_label,
        cash_by_currency=effective_cash if (cash_total_reliable and withdrawal_usable) else None,
        option_ctx=option_positions_context,
        cash_usable=cash_total_reliable,
        withdrawal_usable=withdrawal_usable,
        ledger_error=occupancy_ledger_error,
        assigned_by_currency=assigned_by_ccy,
        assigned_blocked_currencies=assigned_blocked,
        assigned_usable=assignment_usable,
        assigned_unavailable_reason=assigned_unavail_reason,
        now_utc=max(as_of_values) if as_of_values else None,
        market_day_status_fn=scheduled_market_day_status,
    )
    occupancy_dict = occupancy.to_dict()
    secured_reliable = (
        secured_source_reliable
        and unavailable_reliable
        and assignment_usable
        and not occupancy.blocked_currencies
    )
    reason = "ok"
    opening: dict[str, float] = (
        dict(occupancy.conservative_available_by_currency)
        if cash_total_reliable and withdrawal_usable and assignment_usable and secured_source_reliable
        else {}
    )
    if snapshot_mismatch:
        reason = "cash_position_snapshot_mismatch"
        data_gaps.append(
            {
                "scope": "funds",
                "kind": "option_opening_available",
                "reason": "cash_position_snapshot_mismatch",
            }
        )
    elif not assignment_usable:
        reason = assigned_unavail_reason or "assignment_cash_reserve_unavailable"
        data_gaps.append(
            {
                "scope": "funds",
                "kind": "option_opening_available",
                "reason": reason,
            }
        )
    elif not secured_reliable:
        if reason == "ok":
            reason = "option_cash_secured_unavailable"
        data_gaps.append(
            {
                "scope": "funds",
                "kind": "option_opening_available",
                "reason": reason,
            }
        )
    if not cash_total_reliable:
        reason = "portfolio_cash_unavailable"
    if not withdrawal_usable:
        reason = "withdrawal_reserve_unavailable"

    display_fx, fx_mismatch, fx_hash = (display_fx_context if display_fx_context is not None
        else _display_exchange_rates(option_positions_context, portfolio_context))
    rates = display_fx.get("rates")
    rates = rates if isinstance(rates, Mapping) else {}
    usdcny_rate = _number(rates.get("USDCNY"))
    cny_per_hkd_rate = _number(rates.get("HKDCNY"))
    cash_total_cny: float | None = None
    if cash_total_reliable:
        cash_total_cny = _sum_layered_cash_to_cny(
            native_cash=cash_native,
            aggregate_cash=cash_aggregate_total,
            fallback_cash=cash_total,
            usdcny_rate=usdcny_rate,
            cny_per_hkd_rate=cny_per_hkd_rate,
        )
    if cash_total_cny is None:
        data_gaps.append({"scope": "funds", "kind": "cash_total_cny", "reason": "cash_total_cny_unavailable"})
    secured_total_cny = (
        sum_by_currency_to_cny(
            secured or {},
            usdcny_exchange_rate=usdcny_rate,
            cny_per_hkd_exchange_rate=cny_per_hkd_rate,
        ) if secured_reliable else None
    )
    opening_cny: float | None = None
    if cash_total_cny is not None and secured_total_cny is not None and withdrawal_usable:
        effective_cny = _sum_layered_cash_to_cny(
            native_cash=cash_native_effective,
            aggregate_cash=cash_aggregate_total,
            fallback_cash=effective_cash,
            usdcny_rate=usdcny_rate,
            cny_per_hkd_rate=cny_per_hkd_rate,
        )
        if effective_cny is not None:
            from decimal import Decimal

            opening_cny = float(Decimal(str(effective_cny)) - Decimal(str(secured_total_cny)))
    cash_power_total_cny = (
        sum_by_currency_to_cny(
            cash_power,
            usdcny_exchange_rate=usdcny_rate,
            cny_per_hkd_exchange_rate=cny_per_hkd_rate,
        ) if cash_power else None
    )
    cash_sources_for_fx = (
        (cash_native or {}, cash_aggregate_total or {})
        if _layered_cash_matches_fallback(cash_native, cash_aggregate_total, cash_total)
        else (cash_total or {},)
    )
    needed_pairs = {
        f"{currency}CNY"
        for amounts in (*cash_sources_for_fx, secured or {})
        for currency, amount in amounts.items() if currency in {"USD", "HKD"} and amount
    }
    pairs = display_fx.get("pairs") if isinstance(display_fx.get("pairs"), Mapping) else {}
    missing_pairs = [pair for pair in sorted(needed_pairs) if pair not in rates]
    fx_reason_labels = {
        "missing_verified_quote": "缺少已核实报价",
        "calendar_or_timestamp_unknown": "报价时间或休市日历不明",
        "trading_session_gap": "交易时段断档",
        "calendar_unknown": "休市日历不明",
        "stale_quote": "报价过期",
    }
    fx_reason = (
        "批次汇率快照不一致" if fx_mismatch else
        "汇率证据不足：" + "、".join(
            f"{pair[:3]}/CNY {fx_reason_labels.get(str((pairs.get(pair) or {}).get('reason')), '不可用')}"
            for pair in missing_pairs
        ) if missing_pairs else "暂不支持所需币种折算"
    )

    return (
        {
            "as_of_utc": max(as_of_values).astimezone(timezone.utc).isoformat() if as_of_values else "",
            "cash_total_by_currency": (cash_total or {}) if cash_total_reliable else {},
            **({"cash_native_by_currency": dict(cash_native)}
               if cash_total_reliable and cash_native is not None else {}),
            **({"cash_aggregate_by_display_currency": dict(portfolio_context.get("cash_aggregate_by_display_currency") or {})}
               if cash_total_reliable and isinstance(portfolio_context.get("cash_aggregate_by_display_currency"), Mapping) else {}),
            **({"cash_aggregate_total_by_display_currency": dict(cash_aggregate_total)}
               if cash_total_reliable and cash_aggregate_total is not None else {}),
            **({"cash_display_currency": portfolio_context.get("cash_display_currency")}
               if cash_total_reliable and portfolio_context.get("cash_display_currency") else {}),
            **({"cash_power_by_currency": dict(cash_power)} if cash_power else {}),
            **({"cash_power_total_cny": cash_power_total_cny} if cash_power_total_cny is not None else {}),
            "cash_snapshot": portfolio_context.get("cash_snapshot"),
            "assignment_pending": portfolio_context.get("assignment_pending"),
            "withdrawal_reserve": portfolio_context.get("withdrawal_reserve"),
            **({"assignment_cash_reserve": dict(asgn_reserve)} if isinstance(asgn_reserve, Mapping) else {}),
            **({"temporary_double_suppression_notice": asgn_reserve.get("temporary_double_suppression_notice")}
               if isinstance(asgn_reserve, Mapping) and asgn_reserve.get("temporary_double_suppression_notice") else {}),
            **({"cash_secured_unavailable_by_symbol": dict(unavailable)}
               if isinstance(unavailable, Mapping) and unavailable else {}),
            "cash_secured_unavailable_by_ccy": dict(unavailable_by_ccy) if isinstance(unavailable_by_ccy, Mapping) else {},
            "cash_secured_pending_by_symbol_by_ccy": option_positions_context.get("cash_secured_pending_by_symbol_by_ccy") or {},
            "cash_occupancy_scope_status": occupancy.scope_status,
            "cash_occupancy_by_currency": occupancy_dict["by_currency"],
            "pending_reservations": occupancy_dict["pending_reservations"],
            "option_opening_available_by_currency": opening,
            "cash_total_cny": cash_total_cny,
            "cash_secured_total_cny": secured_total_cny,
            "option_opening_available_cny": opening_cny,
            "cash_total_reliable": cash_total_reliable,
            "option_opening_reliable": cash_total_reliable and secured_reliable and withdrawal_usable,
            "cash_total_cny_unavailable_reason": "现金来源不可靠" if not cash_total_reliable else fx_reason,
            "option_opening_cny_unavailable_reason": reason if not (cash_total_reliable and secured_reliable and withdrawal_usable) else fx_reason,
            "fx_snapshot_sha256": fx_hash,
            "fx_pairs": {
                pair: {key: row.get(key) for key in ("source", "quote_at_utc", "quality", "reason")}
                for pair, row in pairs.items() if isinstance(row, Mapping)
            },
            "available": bool(
                cash_total_reliable and (opening or opening_cny is not None)
            ),
            "reason": reason,
        },
        cash_total_reliable,
    )


def _currency_amounts(value: Any) -> dict[str, float] | None:
    if not isinstance(value, Mapping):
        return None
    out: dict[str, float] = {}
    for raw_currency, raw_amount in value.items():
        currency = _text(raw_currency).upper()
        amount = _number(raw_amount)
        if not currency or amount is None:
            return None
        out[currency] = amount
    return {currency: out[currency] for currency in sorted(out)}


def _build_candidate_index(
    *,
    account: str,
    market: str,
    market_date: str,
    ranked_puts: list[dict[str, Any]],
    ranked_calls: list[dict[str, Any]],
    wheel_rows: list[dict[str, Any]],
    data_gaps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    families = (
        ("sell_put", ranked_puts, _sell_put_capacity),
        ("covered_call", ranked_calls, _covered_call_capacity),
        ("wheel", wheel_rows, _wheel_capacity),
    )
    for family, rows, capacity_fn in families:
        for rank, row in enumerate(rows, start=1):
            capacity = capacity_fn(row)
            if capacity is None or int(capacity.get("contracts_available") or 0) < 1:
                continue
            if not _candidate_contract_is_complete(row, family=family):
                data_gaps.append(_row_gap(row, family, "candidate_identity_fields_incomplete"))
                continue
            try:
                identity = build_daily_brief_candidate_identity(
                    account=account,
                    market=market,
                    symbol=row.get("symbol"),
                    strategy_family=family,
                    position_lot_id=row.get("position_lot_id"),
                    wheel_branch_id=row.get("wheel_branch_id"),
                )
            except ValueError:
                data_gaps.append(_row_gap(row, family, "candidate_identity_invalid"))
                continue
            current = grouped.get(identity)
            if current is not None:
                current["contract_count"] += 1
                continue
            event_risk = _candidate_event_risk(
                row,
                family=family,
                market_date=market_date,
            )
            representative = _candidate_view(
                row,
                family=family,
                rank=rank,
                capacity=capacity,
                event_risk=event_risk,
            )
            canonical = canonical_symbol(row.get("symbol"))
            representative["symbol"] = canonical
            representative["strategy_family"] = family
            grouped[identity] = {
                "identity": identity,
                "symbol": canonical,
                "strategy_family": family,
                "representative": representative,
                "contract_count": 1,
            }
    return [grouped[identity] for identity in sorted(grouped)]


def _candidate_contract_is_complete(row: Mapping[str, Any], *, family: str) -> bool:
    return all(
        (
            _text(row.get("contract_symbol") or row.get("code")),
            _text(row.get("expiration") or row.get("expiration_ymd")),
            _number(row.get("strike")),
            (
                _text(row.get("wheel_branch_id") or row.get("position_lot_id"))
                if family == "wheel"
                else True
            ),
        )
    )


def _sell_put_capacity(row: Mapping[str, Any]) -> dict[str, Any] | None:
    result = compute_sell_put_cash_capacity(
        cash_required_native=row.get("cash_required_native"),
        cash_free_effective_native=row.get("cash_free_effective_native"),
        cash_native_currency=row.get("cash_native_currency"),
        cash_required_cny=row.get("cash_required_cny"),
        cash_free_cny=row.get("cash_free_cny"),
        cash_free_total_cny=row.get("cash_free_total_cny"),
        cash_required_usd=row.get("cash_required_usd"),
        cash_free_usd=row.get("cash_free_usd"),
    )
    if result.basis is None or result.cash_required is None or result.cash_free is None or result.cash_required <= 0:
        return None
    contracts = int(result.max_new_contracts)
    return {
        "contracts_available": contracts,
        "basis": result.basis,
        "cash_free": float(result.cash_free),
        "cash_required_per_contract": float(result.cash_required),
        "accepted": bool(result.accepted),
        "reason": result.reason,
        "contract_symbol": _text(row.get("contract_symbol") or row.get("code")).upper(),
    }


def _covered_call_capacity(row: Mapping[str, Any]) -> dict[str, Any] | None:
    if "shared_coverage_allocation" in row:
        allocation = row["shared_coverage_allocation"]
        if not isinstance(allocation, Mapping):
            return None
        quantities = {
            key: _number(allocation.get(key))
            for key in (
                "granted_contracts", "granted_shares", "multiplier",
                "capacity_before", "capacity_after",
            )
        }
        if any(
            value is None or value < 0 or not value.is_integer()
            for value in quantities.values()
        ):
            return None
        contracts = int(quantities["granted_contracts"])
        multiplier = int(quantities["multiplier"])
        reason = allocation.get("allocation_reason")
        if (
            multiplier <= 0
            or multiplier != _number(row.get("multiplier"))
            or quantities["granted_shares"] != contracts * multiplier
            or quantities["capacity_before"] - quantities["capacity_after"]
            != quantities["granted_shares"]
            or (
                contracts > 0
                and (
                    allocation.get("allocation_status") != "allocated"
                    or reason not in {
                        "share_capacity_supported", "share_capacity_partially_supported"
                    }
                )
            )
            or (
                contracts == 0
                and (
                    allocation.get("allocation_status") != "blocked"
                    or reason != "share_capacity_insufficient"
                )
            )
        ):
            return None
        return {
            "contracts_available": contracts,
            "shares_available_for_cover": int(quantities["capacity_before"]),
            "multiplier": multiplier,
            "accepted": contracts >= 1,
            "reason": reason,
            "contract_symbol": _text(row.get("contract_symbol") or row.get("code")).upper(),
        }
    explicit = _number(row.get("call_covered_contracts_available"))
    result = compute_sell_call_share_capacity(
        shares_total=row.get("shares_total") if row.get("shares_total") is not None else row.get("shares"),
        shares_can_sell=row.get("shares_can_sell"),
        shares_locked=row.get("shares_locked") or 0,
        shares_available_for_cover=row.get("shares_available_for_cover"),
        multiplier=row.get("multiplier"),
    )
    if explicit is None and _number(row.get("multiplier")) is None:
        return None
    contracts = max(0, int(explicit)) if explicit is not None else int(result.covered_contracts_available)
    return {
        "contracts_available": contracts,
        "shares_total": int(result.shares_total),
        "shares_can_sell": result.shares_can_sell,
        "shares_eligible": int(result.shares_eligible),
        "shares_locked": int(result.shares_locked),
        "shares_available_for_cover": int(result.shares_available_for_cover),
        "multiplier": _number(row.get("multiplier")),
        "accepted": contracts >= 1,
        "reason": result.reason if explicit is None else ("share_capacity_supported" if contracts >= 1 else "share_capacity_insufficient"),
        "contract_symbol": _text(row.get("contract_symbol") or row.get("code")).upper(),
    }


def _wheel_capacity(row: Mapping[str, Any]) -> dict[str, Any]:
    contracts = max(0, int(row.get("granted_contracts") or 0))
    direction = _text(row.get("direction") or "call").lower()
    return {
        "contracts_available": contracts,
        "accepted": contracts >= 1,
        "reason": (
            f"{'cash' if direction == 'put' else 'share'}_capacity_supported"
            if contracts >= 1
            else f"{'cash' if direction == 'put' else 'share'}_capacity_insufficient"
        ),
        "contract_symbol": _text(
            row.get("contract_symbol") or row.get("code")
        ).upper(),
    }


def _candidate_action(
    row: Mapping[str, Any],
    *,
    family: str,
    account: str,
    rank: int,
    capacity: Mapping[str, Any] | None = None,
    event_risk: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    option_type = (
        _text(row.get("direction")).lower()
        if family == "wheel"
        else "put"
        if family == "sell_put"
        else "call"
    )
    contracts = int((capacity or {}).get("contracts_available") or 0)
    return {
        "priority": _priority_from_row(row, default="P1"),
        "state": "active" if contracts >= 1 else "blocked",
        "action_type": "open_candidate",
        "strategy_family": family,
        "account": account,
        "symbol": _text(row.get("symbol")).upper(),
        "option_type": option_type,
        "side": "short",
        "expiration": _text(row.get("expiration") or row.get("expiration_ymd")),
        "strike": row.get("strike"),
        "contract_symbol": _text(row.get("contract_symbol") or row.get("code")).upper(),
        "position_lot_id": _text(row.get("position_lot_id")),
        "wheel_branch_id": _text(row.get("wheel_branch_id")),
        "title": (
            "CSP 候选"
            if family == "sell_put"
            else f"Wheel {option_type.title()} 候选"
            if family == "wheel"
            else "CC 候选"
        ),
        "reason": _text(row.get("reason") or (capacity or {}).get("reason") or "已通过现有候选过滤"),
        "metrics": {**_candidate_metrics(row, rank=rank), "capacity": dict(capacity or {})},
        "event_risk": dict(event_risk or {}),
        "source": _source_view(row),
    }


def _candidate_view(
    row: Mapping[str, Any],
    *,
    family: str,
    rank: int,
    capacity: Mapping[str, Any] | None = None,
    event_risk: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    metrics_map = _candidate_metrics(row, rank=rank)
    for vol_key in (
        "ohlc_rv_parkinson",
        "ohlc_rv_yang_zhang",
        "intraday_vol_ratio",
        "intraday_vol_underestimation_alert",
        "rv_cone_status",
        "cone_sample_count",
        "cone_start_date",
        "cone_end_date",
        "rv_percentile_observed",
        "rv_percentile_252d",
        "low_vol_cone_alert",
        "rv_direction_status",
        "rv_direction_reason",
        "rv_20_60_ratio",
        "rv_20_5d_delta",
        "rv_20_5d_rel_change",
        "rv_20_5d_slope",
        "iv_direction_status",
        "iv_direction_reason",
        "iv_history_sessions",
        "atm_iv_latest",
        "atm_iv_change_abs",
        "atm_iv_change_rel",
        "atm_iv_drawdown_from_peak_abs",
        "atm_iv_drawdown_from_peak_rel",
        "vol_direction_status",
        "vol_direction_basis",
        "rv_jump_contaminated",
        "rv_jump_max_var_share",
        "rv_jump_cleaned_rv",
        "rv_jump_inflation_ratio",
        "rv_jump_peak_date",
        "rv_jump_peak_return",
    ):
        if row.get(vol_key) not in (None, ""):
            metrics_map[vol_key] = _json_safe(row.get(vol_key))
    return {
        "candidate_id": _text(row.get("candidate_id")),
        "rank": rank,
        "symbol": _text(row.get("symbol")).upper(),
        "option_type": (
            _text(row.get("direction")).lower()
            if family == "wheel"
            else "put"
            if family == "sell_put"
            else "call"
        ),
        "contract_symbol": _text(row.get("contract_symbol") or row.get("code")).upper(),
        "position_lot_id": _text(row.get("position_lot_id")),
        "wheel_branch_id": _text(row.get("wheel_branch_id")),
        "expiration": _text(row.get("expiration") or row.get("expiration_ymd")),
        "strike": _number(row.get("strike")),
        "priority": _priority_from_row(row, default="P1"),
        "metrics": metrics_map,
        "capacity": dict(capacity or {}),
        "event_risk": dict(event_risk or {}),
        "source": _source_view(row),
        **required_data_coverage_fields(row),
    }


def _has_nonempty_event_list(value: Any) -> bool:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return False
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            return False
        return isinstance(decoded, list) and bool(decoded)
    return isinstance(value, (list, tuple)) and bool(value)


def _candidate_has_nonblocking_earnings(item: Mapping[str, Any]) -> bool:
    ev = item.get("event_risk")
    if not isinstance(ev, Mapping):
        return False
    if _has_nonempty_event_list(ev.get("nonblocking_events")) or _has_nonempty_event_list(
        ev.get("earnings_nonblocking_events")
    ):
        return True
    dates = str(ev.get("earnings_nonblocking_event_dates") or ev.get("nonblocking_event_dates") or "").strip()
    if dates:
        return True
    classification = str(ev.get("classification") or ev.get("earnings_classification") or "").strip().lower()
    return classification == "nonblocking"


def _candidate_is_earnings_free(item: Mapping[str, Any]) -> bool:
    ev = item.get("event_risk")
    if not isinstance(ev, Mapping):
        return False
    if _text(ev.get("user_state")).lower() != "confirmed_none" or ev.get("reliable") is not True:
        return False
    coverage = ev.get("coverage")
    if not isinstance(coverage, Mapping):
        return False
    if _text(coverage.get("earnings")).lower() != "complete":
        return False
    if _text(coverage.get("earnings_hard")).lower() != "complete":
        return False
    if _text(coverage.get("earnings_soft")).lower() not in {"complete", "not_applicable"}:
        return False
    if (
        ev.get("has_event") is True
        or ev.get("earnings_has_event") is True
        or ev.get("in_attention_window") is True
        or ev.get("nearest_event") is not None
        or _has_nonempty_event_list(ev.get("events"))
        or _has_nonempty_event_list(ev.get("blocking_events"))
        or _has_nonempty_event_list(ev.get("earnings_blocking_events"))
    ):
        return False
    return not _candidate_has_nonblocking_earnings(item)


def _attach_non_earnings_alternatives(candidates: list[dict[str, Any]]) -> None:
    """Attach the highest-ranked same-symbol earnings-free accepted alternative to cross-earnings Top1."""
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for item in candidates:
        sym = _text(item.get("symbol")).upper()
        if sym:
            by_symbol.setdefault(sym, []).append(item)
    for sym_items in by_symbol.values():
        if not sym_items:
            continue
        top1 = sym_items[0]
        if not _candidate_has_nonblocking_earnings(top1):
            continue
        alt = next((cand for cand in sym_items[1:] if _candidate_is_earnings_free(cand)), None)
        if alt is None:
            continue
        alt_metrics = alt.get("metrics") if isinstance(alt.get("metrics"), Mapping) else {}
        top1["non_earnings_alternative"] = {
            "contract_symbol": alt.get("contract_symbol"),
            "expiration": alt.get("expiration"),
            "strike": alt.get("strike"),
            "dte": alt_metrics.get("dte"),
            "annualized_return": alt_metrics.get("annualized_return"),
            "net_income": alt_metrics.get("net_income"),
            "currency": alt_metrics.get("currency"),
        }


def _close_action(row: Mapping[str, Any], *, account: str) -> dict[str, Any]:
    return {
        "priority": _priority_from_row(row, default="P2"),
        "state": "active",
        "action_type": "close_position",
        "strategy_family": _text(row.get("strategy_family") or row.get("strategy") or "close_advice").lower(),
        "account": account,
        "symbol": _text(row.get("symbol")).upper(),
        "option_type": _text(row.get("option_type")).lower(),
        "side": _text(row.get("position_side") or "short").lower(),
        "expiration": _text(row.get("expiration")),
        "strike": row.get("strike"),
        "contract_symbol": _text(row.get("contract_symbol")).upper(),
        "position_lot_id": _text(row.get("position_lot_id")),
        "strategy_group_id": _text(row.get("strategy_group_id")),
        "leg_role": _text(row.get("leg_role")).lower(),
        "source_stock_lot_id": _text(row.get("source_stock_lot_id")),
        "title": "提前止盈提醒",
        "reason": _text(row.get("reason")),
        "recommendation_state": _text(
            row.get("recommendation_state")
        ).lower(),
        "policy_version": _text(row.get("policy_version")),
        "metrics": {
            key: _json_safe(row.get(key))
            for key in (
                "contracts_open",
                "ask",
                "dte",
                "delta",
                "remaining_trading_sessions",
                "remaining_trading_sessions_min",
                "remaining_trading_sessions_max",
                "trading_calendar_status",
                "original_dte",
                "remaining_term_ratio",
                "net_capture_ratio",
                "capital_basis",
                "remaining_max_annualized_return",
                "unlock_cost_rate",
                "currency",
                "opening_net_credit",
                "all_in_close_cost",
                "close_cost_ratio",
                "estimated_pnl_if_close_net",
            )
            if row.get(key) is not None
        },
        "source": _source_view(row),
    }


def _position_view(
    row: Mapping[str, Any],
    *,
    notification_eligible: bool,
    close_actionable: bool,
) -> dict[str, Any]:
    fields = (
        "position_lot_id",
        "strategy_group_id",
        "leg_role",
        "source_stock_lot_id",
        "source_wheel_branch_id",
        "strategy",
        "position_side",
        "symbol",
        "currency",
        "option_type",
        "expiration",
        "strike",
        "contract_symbol",
        "reason",
        "evaluation_status",
        "quote_status",
        "recommendation_state",
        "policy_version",
        "decision_basis",
        "decision_evidence_status",
        "delta",
        "remaining_trading_sessions",
        "remaining_trading_sessions_min",
        "remaining_trading_sessions_max",
        "trading_calendar_status",
        "trading_calendar_reason",
        "last_trading_at_utc",
        "assignment_deadline_at_utc",
        "event_at_utc",
    )
    out = {field: _json_safe(row.get(field)) for field in fields}
    coverage_fields = required_data_coverage_fields({**row, "expiration": None})
    out.update(coverage_fields)
    out["advice_kind"] = "close_advice"
    out["notification_eligible"] = notification_eligible
    out["close_actionable"] = close_actionable
    if "roll_advice" in row:
        out["roll_advice"] = row["roll_advice"]
        out["roll_notification_eligible"] = True
    parsed_alerts = parse_position_risk_alerts(row.get("risk_alerts_json") or row.get("risk_alerts"))
    if parsed_alerts:
        out["risk_alerts"] = parsed_alerts
        if row.get("spot") is not None:
            out["spot"] = _json_safe(row["spot"])
        if row.get("account"):
            out["account"] = _text(row["account"])
        out["highest_risk_alert_severity"] = highest_severity_from_row(row)
    out["metrics"] = {
        key: _json_safe(row.get(key))
        for key in (
            "ask",
            "dte",
            "unlock_cost_rate",
            "otm_distance",
            "previous_otm_distance",
            "previous_abs_delta",
            "delta",
            "remaining_trading_sessions",
            "remaining_trading_sessions_min",
            "remaining_trading_sessions_max",
            "remaining_term_ratio",
            "net_capture_ratio",
            "capital_basis",
            "remaining_max_annualized_return",
            "all_in_close_cost",
            "close_cost_ratio",
            "estimated_pnl_if_close_net",
        )
        if row.get(key) is not None
    }
    out["metrics"].update(coverage_fields)
    out["strategy_family"] = _text(
        row.get("strategy_family") or row.get("strategy") or "close_advice"
    ).lower()
    return out



def _blocked_action(account: str, market: str, blockers: list[str]) -> dict[str, Any]:
    return {
        "priority": "P0",
        "state": "blocked",
        "action_type": "resolve_data_blocker",
        "strategy_family": "account",
        "account": account,
        "symbol": "",
        "option_type": "",
        "side": "",
        "expiration": "",
        "strike": None,
        "contract_symbol": "",
        "title": f"{market} 日报不可行动",
        "reason": "; ".join(blockers),
        "metrics": {"blockers": list(blockers)},
        "source": {"kind": "daily_decision_brief_assembler"},
    }


def _candidate_metrics(row: Mapping[str, Any], *, rank: int) -> dict[str, Any]:
    keys = (
        "symbol_concentration_current",
        "position_sizing_basis",
        "symbol_concentration_after_existing_assignments",
        "portfolio_nav_cny",
        "breakeven",
        "net_cash_basis",
        "max_loss_per_share",
        "max_loss_per_contract",
        "max_loss_per_contract_cny",
        "max_loss_nav_pct_per_contract",
        "portfolio_nav_after_existing_assignments_cny",
        "portfolio_nav_after_candidate_assignment_cny",
        "concentration_unavailable_reason",
        "symbol_concentration_after_existing_puts",
        "symbol_concentration_after",
        "portfolio_risk_warnings",
        "spot",
        "mid",
        "sell_limit",
        "price_tick",
        "currency",
        "bid",
        "ask",
        "spread_ratio",
        "half_spread_cost",
        "delta",
        "call_delta",
        "dte",
        "net_income",
        "period_net_return",
        "period_net_return_on_cash_basis",
        "period_net_premium_return",
        "annualized_return",
        "annualized_net_return_on_cash_basis",
        "annualized_net_premium_return",
        "annualized_net_credit_yield",
        "net_credit",
        "net_debit",
        "funding_ratio",
        "net_credit_retention",
        "call_cost_to_put_credit",
        "combo_spread_ratio",
        "candidate_call_net_premium",
        "candidate_put_net_premium",
        "allocated_prior_stock_sale_net_proceeds",
        "projected_assignment_total",
        "replenishment_cash_remainder",
        "projected_lifecycle_net_pnl_if_called",
        "projected_lifecycle_return_if_called",
        "projected_lifecycle_pnl_scope",
    )
    out = {"rank": rank}
    for key in keys:
        raw = row.get(key)
        if raw is None:
            continue
        if key in {"spread_ratio", "half_spread_cost"}:
            numeric = _number(raw)
            if numeric is not None:
                out[key] = numeric
            continue
        out[key] = _json_safe(raw)
    tier = (row.get("ranking") or {}).get("net_delivery_tier")
    if isinstance(tier, Mapping):
        out["net_delivery_tier"] = _json_safe(tier)
    out.update(required_data_coverage_fields(row))
    return out


def _priority_from_row(row: Mapping[str, Any], *, default: str) -> str:
    raw = next(
        (
            _text(row.get(key))
            for key in ("priority", "alert_level", "tier")
            if _text(row.get(key))
        ),
        "",
    )
    upper = raw.upper()
    if upper in {"P0", "P1", "P2"}:
        return upper
    lowered = raw.lower()
    if lowered in {"strong", "critical", "urgent", "high"}:
        return "P0"
    if lowered in {"medium", "warning", "warn"}:
        return "P1"
    if lowered:
        return "P2"
    return default


def _row_market(row: Mapping[str, Any]) -> str | None:
    explicit = _text(row.get("market") or row.get("broker")).upper()
    if explicit in {"US", "HK", "CN"}:
        return explicit
    return symbol_market(row.get("symbol") or row.get("underlier"))


def _dedupe_rows(rows: list[dict[str, Any]], *, family: str) -> list[dict[str, Any]]:
    seen: set[tuple[str, ...]] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        if family == "wheel":
            identity = (
                _text(row.get("wheel_branch_id") or row.get("position_lot_id")),
            )
        else:
            identity = (
                _text(row.get("symbol")).upper(),
                _text(row.get("contract_symbol") or row.get("code")).upper(),
                _text(row.get("expiration") or row.get("expiration_ymd")),
                _text(row.get("strike")),
            )
        if identity in seen:
            continue
        seen.add(identity)
        out.append(row)
    return out


def _dedupe_close_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, ...]] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        identity = (
            _text(row.get("position_lot_id")),
            _text(row.get("symbol")).upper(),
            _text(row.get("option_type")).lower(),
            _text(row.get("expiration")),
            _text(row.get("strike")),
        )
        if identity in seen:
            continue
        seen.add(identity)
        out.append(row)
    return out


def _dedupe_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from domain.domain.daily_decision_brief import build_daily_brief_action_id

    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for action in actions:
        action_id = build_daily_brief_action_id(action)
        if action_id in seen:
            continue
        seen.add(action_id)
        out.append(action)
    return out


def _row_gap(row: Mapping[str, Any], family: str, reason: str) -> dict[str, Any]:
    return {
        "scope": "candidate",
        "strategy_family": family,
        "symbol": _text(row.get("symbol")).upper(),
        "contract_symbol": _text(
            row.get("contract_symbol") or row.get("put_contract_symbol") or row.get("code")
        ).upper(),
        "reason": reason,
        "source": _source_view(row),
    }


def _append_candidate_earnings_context_gap(
    row: Mapping[str, Any],
    *,
    family: str,
    data_gaps: list[dict[str, Any]],
) -> None:
    if _text(row.get("earnings_soft_coverage_status")).lower() != "partial":
        return
    raw_reason_codes = row.get("earnings_soft_reason_codes")
    reason_codes = (
        [str(item) for item in raw_reason_codes]
        if isinstance(raw_reason_codes, (list, tuple))
        else []
    )
    gap = _row_gap(row, family, "earnings_soft_coverage_partial")
    gap.update(
        {
            "severity": "warning",
            "actionable": False,
            "reason_codes": reason_codes,
        }
    )
    data_gaps.append(gap)


def _source_view(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "final_candidate_id": _text(row.get("final_candidate_id")),
        "candidate_snapshot_hash": _text(row.get("candidate_snapshot_hash")),
        "path": _text(row.get("_source_path")),
        "row": int(row.get("_source_row") or 0),
    }


def _candidate_earnings_comparable_chain_id(
    row: Mapping[str, Any],
    *,
    family: str,
    market_date: str,
    symbol: str,
    expirations: Mapping[str, Any],
) -> str:
    def strict_date(value: Any) -> date | None:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None

    market = symbol_market(symbol)
    snapshot_hash = row.get("earnings_snapshot_hash")
    window = row.get("earnings_window_days")
    if (
        family not in {"sell_put", "covered_call", "wheel"}
        or not symbol or canonical_symbol(symbol) != symbol or market not in {"US", "HK"}
        or not isinstance(snapshot_hash, str)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", snapshot_hash)
        or row.get("earnings_policy_version") != EARNINGS_NEAR_EXPIRY_POLICY_VERSION
        or not (
            type(window) is int
            or (isinstance(window, str) and re.fullmatch(r"[0-9]+", window))
        )
    ):
        return ""
    # Compare canonical digits without accepting truncation or unbounded integer parsing.
    if str(window).lstrip("0") != str(EARNINGS_NEAR_EXPIRY_WINDOW_DAYS):
        return ""
    as_of = strict_date(market_date)
    if as_of is None or strict_date(row.get("earnings_market_date")) != as_of:
        return ""
    expected_labels = {"contract"}
    if set(expirations) != expected_labels:
        return ""
    expiry_dates = {label: strict_date(value) for label, value in expirations.items()}
    if any(value is None for value in expiry_dates.values()) or len(set(expiry_dates.values())) != 1:
        return ""
    expiry = next(iter(expiry_dates.values()))
    assert expiry is not None
    if expiry < as_of:
        return ""
    hard_start = expiry - timedelta(days=min(EARNINGS_NEAR_EXPIRY_WINDOW_DAYS, (expiry - as_of).days))
    if (
        row.get("earnings_hard_coverage_status") != "complete"
        or strict_date(row.get("earnings_hard_window_start")) != hard_start
        or strict_date(row.get("earnings_hard_window_end")) != expiry
    ):
        return ""
    if hard_start > as_of:
        soft_start, soft_end = as_of.isoformat(), (hard_start - timedelta(days=1)).isoformat()
        soft_status = "complete"
        if (
            strict_date(row.get("earnings_soft_window_start")) != as_of
            or strict_date(row.get("earnings_soft_window_end")) != hard_start - timedelta(days=1)
        ):
            return ""
    else:
        soft_start = soft_end = None
        soft_status = "not_applicable"
        if any(row.get(key) not in (None, "") for key in (
            "earnings_soft_window_start", "earnings_soft_window_end",
        )):
            return ""
    if row.get("earnings_soft_coverage_status") != soft_status:
        return ""
    return "earnings-comparable-v1:" + canonical_sha256({
        "provider": "opend", "market": market, "market_date": market_date,
        "symbol": symbol, "family": family,
        "expirations": {label: value.isoformat() for label, value in expiry_dates.items()},
        "policy_version": EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
        "window_days": EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
        "hard": {"status": "complete", "start": hard_start.isoformat(), "end": expiry.isoformat()},
        "soft": {"status": soft_status, "start": soft_start, "end": soft_end},
    })


def _candidate_event_risk(
    row: Mapping[str, Any],
    *,
    family: str,
    market_date: str,
) -> dict[str, Any]:
    symbol = canonical_symbol(row.get("symbol")) or _text(row.get("symbol")).upper()
    expirations = {"contract": row.get("expiration") or row.get("expiration_ymd")}
    snapshot_hash = _text(row.get("earnings_snapshot_hash"))
    provenance = {"evidence_snapshot_hash": snapshot_hash} if snapshot_hash else {}
    status = _text(row.get("earnings_evidence_status")).lower()
    if status != "ready":
        return {
            "user_state": "unknown",
            "reason_code": _text(row.get("earnings_reason_code"))
            or "earnings_evidence_unavailable",
            "reliable": False,
            "symbol": symbol,
            "selected_provider": "opend",
            "evidence_chain_id": "",
            **provenance,
            "coverage": {
                "earnings": status or "unavailable",
                "earnings_hard": _text(
                    row.get("earnings_hard_coverage_status")
                ).lower()
                or "unavailable",
                "earnings_soft": _text(
                    row.get("earnings_soft_coverage_status")
                ).lower()
                or "unavailable",
            },
            "nearest_event": None,
            "events": [],
            "days_to_event": None,
            "expiration_relations": {},
            "in_attention_window": False,
        }
    if (
        _text(row.get("earnings_policy_version"))
        != EARNINGS_NEAR_EXPIRY_POLICY_VERSION
        or int(_number(row.get("earnings_window_days")) or -1)
        != EARNINGS_NEAR_EXPIRY_WINDOW_DAYS
    ):
        return {
            "user_state": "unknown",
            "reason_code": "earnings_policy_evidence_legacy_or_invalid",
            "reliable": False,
            "symbol": symbol,
            "selected_provider": "opend",
            "evidence_chain_id": "",
            **provenance,
            "coverage": {"earnings": "unavailable"},
            "nearest_event": None,
            "events": [],
            "days_to_event": None,
            "expiration_relations": {},
            "in_attention_window": False,
        }

    raw_events = row.get("earnings_events") or []
    if isinstance(raw_events, str):
        try:
            decoded_events = json.loads(raw_events)
        except json.JSONDecodeError:
            decoded_events = []
        raw_events = decoded_events if isinstance(decoded_events, list) else []
    events = [
        dict(item)
        for item in raw_events
        if isinstance(item, Mapping)
    ]
    if not events:
        events = [
            {"earnings_date": value.strip()}
            for value in _text(row.get("earnings_event_dates")).split(",")
            if value.strip()
        ]
    normalized_events: list[dict[str, Any]] = []
    for item in events:
        event_date = _text(item.get("earnings_date") or item.get("event_date"))
        if not event_date:
            continue
        normalized_events.append(
            {
                **item,
                "event_type": "earnings",
                "event_date": event_date,
                "event_id": _text(item.get("event_id"))
                or f"{symbol}:earnings:{event_date}",
                "source": "opend",
            }
        )
    normalized_events.sort(key=lambda item: _text(item.get("event_date")))
    has_event = row.get("earnings_has_event")
    blocking_has_event = row.get("earnings_blocking_has_event")
    if (
        not isinstance(has_event, bool)
        or not isinstance(blocking_has_event, bool)
        or has_event != bool(normalized_events)
        or (blocking_has_event and not has_event)
    ):
        return {
            "user_state": "unknown",
            "reason_code": "earnings_event_evidence_inconsistent",
            "reliable": False,
            "symbol": symbol,
            "selected_provider": "opend",
            "evidence_chain_id": "",
            **provenance,
            "coverage": {"earnings": "unavailable"},
            "nearest_event": None,
            "events": [],
            "days_to_event": None,
            "expiration_relations": {},
            "in_attention_window": False,
        }
    chain_id = _candidate_earnings_comparable_chain_id(
        row, family=family, market_date=market_date, symbol=symbol, expirations=expirations,
    )
    if not has_event:
        hard_coverage = _text(row.get("earnings_hard_coverage_status")).lower()
        soft_coverage = _text(row.get("earnings_soft_coverage_status")).lower()
        if family in {"sell_put", "covered_call"} and (
            hard_coverage != "complete"
            or soft_coverage not in {"complete", "not_applicable"}
        ):
            soft_partial_only = (
                hard_coverage == "complete" and soft_coverage == "partial"
            )
            return {
                "user_state": "unknown",
                "reason_code": (
                    "earnings_soft_coverage_partial"
                    if soft_partial_only
                    else "earnings_calendar_coverage_incomplete"
                ),
                "reliable": False,
                "symbol": symbol,
                "selected_provider": "opend",
                "evidence_chain_id": "",
                **provenance,
                "coverage": {
                    "earnings": "partial" if soft_partial_only else "unavailable",
                    "earnings_hard": hard_coverage or "unavailable",
                    "earnings_soft": soft_coverage or "unavailable",
                },
                "nearest_event": None,
                "events": [],
                "days_to_event": None,
                "expiration_relations": {},
                "in_attention_window": False,
            }
        return {
            "user_state": "confirmed_none",
            "reason_code": "confirmed_no_upcoming_earnings",
            "reliable": True,
            "symbol": symbol,
            "selected_provider": "opend",
            "evidence_chain_id": chain_id,
            **provenance,
            "coverage": {
                "earnings": "complete",
                "earnings_hard": hard_coverage,
                "earnings_soft": soft_coverage,
            },
            "nearest_event": None,
            "events": [],
            "days_to_event": None,
            "expiration_relations": {},
            "in_attention_window": False,
        }
    nearest = normalized_events[0]
    try:
        event_date = datetime.fromisoformat(_text(nearest["event_date"])).date()
        as_of = datetime.fromisoformat(_text(market_date)).date()
    except ValueError:
        event_date = as_of = None
    relations: dict[str, dict[str, Any]] = {}
    for label, raw_expiration in expirations.items():
        try:
            expiration = datetime.fromisoformat(_text(raw_expiration)).date()
        except ValueError:
            continue
        relation = "after_expiration"
        if event_date is not None and event_date < expiration:
            relation = "before_expiration"
        elif event_date is not None and event_date == expiration:
            relation = "on_expiration"
        relations[label] = {
            "expiration": expiration.isoformat(),
            "relation": relation,
            "days_before_expiration": (
                (expiration - event_date).days
                if event_date is not None
                else None
            ),
        }
    blocking = blocking_has_event
    nonblocking_events = _extract_row_nonblocking_earnings_events(
        row,
        normalized_events=normalized_events,
        blocking=blocking,
    )
    nonblocking_dates = _extract_row_nonblocking_earnings_dates(
        row,
        nonblocking_events=nonblocking_events,
    )
    nonblocking_fields: dict[str, Any] = {}
    if nonblocking_events or nonblocking_dates:
        nonblocking_fields["nonblocking_events"] = nonblocking_events
        nonblocking_fields["earnings_nonblocking_event_dates"] = ",".join(
            nonblocking_dates
        )
    return {
        "user_state": "confirmed_event",
        "reason_code": (
            "confirmed_near_expiry_earnings_event"
            if blocking
            else "confirmed_distant_earnings_event"
        ),
        "reliable": True,
        "symbol": symbol,
        "selected_provider": "opend",
        "evidence_chain_id": chain_id,
        **provenance,
        "coverage": {
            "earnings": "complete",
            "earnings_hard": _text(
                row.get("earnings_hard_coverage_status")
            ).lower(),
            "earnings_soft": _text(
                row.get("earnings_soft_coverage_status")
            ).lower(),
        },
        "nearest_event": nearest,
        "events": normalized_events,
        "days_to_event": (
            (event_date - as_of).days
            if event_date is not None and as_of is not None
            else None
        ),
        "expiration_relations": relations,
        "in_attention_window": blocking,
        **nonblocking_fields,
    }


def _valid_iso_ymd(value: Any) -> str | None:
    raw = _text(value)[:10]
    if len(raw) != 10:
        return None
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


def _extract_row_nonblocking_earnings_events(
    row: Mapping[str, Any],
    *,
    normalized_events: list[dict[str, Any]],
    blocking: bool,
) -> list[dict[str, Any]]:
    raw = row.get("earnings_nonblocking_events")
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            decoded = []
        raw = decoded if isinstance(decoded, list) else []
    parsed: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            ev_date = _valid_iso_ymd(item.get("earnings_date") or item.get("event_date"))
            if ev_date is None:
                continue
            parsed.append({**dict(item), "earnings_date": ev_date, "event_date": ev_date})
    if parsed:
        parsed.sort(key=lambda item: str(item.get("event_date") or ""))
        return parsed
    if not blocking:
        fallback = [
            dict(ev)
            for ev in normalized_events
            if ev.get("blocking") is not True
            and _valid_iso_ymd(ev.get("event_date") or ev.get("earnings_date")) is not None
        ]
        fallback.sort(key=lambda item: str(item.get("event_date") or ""))
        return fallback
    return []


def _extract_row_nonblocking_earnings_dates(
    row: Mapping[str, Any],
    *,
    nonblocking_events: list[dict[str, Any]],
) -> list[str]:
    found: set[str] = set()
    for item in nonblocking_events:
        ev_date = _valid_iso_ymd(item.get("earnings_date") or item.get("event_date"))
        if ev_date is not None:
            found.add(ev_date)
    raw_dates = _text(row.get("earnings_nonblocking_event_dates"))
    if raw_dates:
        for token in raw_dates.split(","):
            ev_date = _valid_iso_ymd(token)
            if ev_date is not None:
                found.add(ev_date)
    return sorted(found)


def _read_json_file_nofollow(path: Path, *, root: Path) -> dict[str, Any] | None:
    try:
        resolved_root = root.resolve()
        candidate_abs = Path(os.path.abspath(os.fspath(path)))
        rel = candidate_abs.relative_to(resolved_root)
    except Exception:
        return None
    cursor = resolved_root
    if cursor.is_symlink():
        return None
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None
    if not cursor.is_file():
        return None
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(cursor, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _load_readonly_symbol_rv_meta(
    *,
    base_path: Path,
    run_id: str,
    market_date: str,
    symbols: Iterable[str],
) -> dict[str, dict[str, Any]]:
    wanted = {
        canonical_symbol(sym) or _text(sym).upper()
        for sym in symbols
        if _text(sym)
    }
    if not wanted:
        return {}

    manifest_path = paths.run_state_dir(base_path, run_id) / "required_data_snapshot_manifest.json"
    result: dict[str, dict[str, Any]] = {}

    if manifest_path.exists() or manifest_path.is_symlink():
        # Authoritative run manifest exists: never fall back to mutable shared raw files.
        manifest = _read_json_file_nofollow(manifest_path, root=base_path)
        if not isinstance(manifest, Mapping):
            return {}
        raw_symbols = manifest.get("symbols")
        if not isinstance(raw_symbols, Mapping):
            return {}
        req_root_rel = _text(manifest.get("required_data_root_relpath"))
        req_root = (
            (manifest_path.parent / req_root_rel).resolve()
            if req_root_rel
            else None
        )
        entries_by_canonical: dict[str, Mapping[str, Any]] = {}
        for key, entry in raw_symbols.items():
            if not isinstance(entry, Mapping):
                continue
            canon = canonical_symbol(key) or _text(key).upper()
            if canon and canon not in entries_by_canonical:
                entries_by_canonical[canon] = entry
        for sym in sorted(wanted):
            entry = entries_by_canonical.get(sym)
            if not isinstance(entry, Mapping):
                continue
            if _text(entry.get("status")).lower() != "ready":
                continue
            rv_meta: Mapping[str, Any] | None = None
            blob_ref = entry.get("scan_blob_ref")
            if isinstance(blob_ref, Mapping):
                try:
                    provider_meta = load_required_data_scan_blob_provider_meta(
                        runtime_root=base_path,
                        blob_ref=blob_ref,
                    )
                    candidate_rv = provider_meta.get("realized_volatility")
                    if isinstance(candidate_rv, Mapping):
                        rv_meta = candidate_rv
                except (RequiredDataBlobError, OSError, ValueError):
                    rv_meta = None
            if rv_meta is None and req_root is not None:
                raw_rel = _text(entry.get("raw_json_relpath"))
                if raw_rel:
                    raw_payload = _read_json_file_nofollow(
                        req_root / raw_rel,
                        root=base_path,
                    )
                    meta_obj = (
                        raw_payload.get("meta")
                        if isinstance(raw_payload, Mapping)
                        else None
                    )
                    candidate_rv = (
                        meta_obj.get("realized_volatility")
                        if isinstance(meta_obj, Mapping)
                        else None
                    )
                    if isinstance(candidate_rv, Mapping):
                        rv_meta = candidate_rv
            if isinstance(rv_meta, Mapping):
                result[sym] = dict(rv_meta)
        return result

    # Legacy single-symbol fallback when no run manifest exists: enforce exact market_date.
    raw_dir = base_path / "output_shared" / "required_data" / "raw"
    if not raw_dir.is_dir() or raw_dir.is_symlink():
        return {}
    try:
        raw_files = sorted(raw_dir.glob("*_required_data.json"))
    except OSError:
        return {}
    for file_path in raw_files:
        stem = file_path.name.removesuffix("_required_data.json")
        canon = canonical_symbol(stem) or _text(stem).upper()
        if canon not in wanted or canon in result:
            continue
        raw_payload = _read_json_file_nofollow(file_path, root=base_path)
        if not isinstance(raw_payload, Mapping):
            continue
        meta_obj = raw_payload.get("meta")
        if not isinstance(meta_obj, Mapping):
            continue
        payload_day = _valid_iso_ymd(meta_obj.get("trading_date"))
        if payload_day != _valid_iso_ymd(market_date):
            continue
        candidate_rv = meta_obj.get("realized_volatility")
        if isinstance(candidate_rv, Mapping):
            result[canon] = dict(candidate_rv)
    return result


_VOL_REGIME_PASSTHROUGH_KEYS = (
    "ohlc_rv_parkinson",
    "ohlc_rv_yang_zhang",
    "intraday_vol_ratio",
    "intraday_vol_underestimation_alert",
    "rv_cone_status",
    "cone_sample_count",
    "cone_start_date",
    "cone_end_date",
    "rv_percentile_observed",
    "rv_percentile_252d",
    "low_vol_cone_alert",
    "rv_direction_status",
    "rv_direction_reason",
    "rv_20_60_ratio",
    "rv_20_5d_delta",
    "rv_20_5d_rel_change",
    "rv_20_5d_slope",
)
_RV_JUMP_PASSTHROUGH_KEYS = (
    "rv_jump_contaminated",
    "rv_jump_max_var_share",
    "rv_jump_cleaned_rv",
    "rv_jump_inflation_ratio",
    "rv_jump_peak_date",
    "rv_jump_peak_return",
)


def _enrich_candidate_families_vol_status_readonly(
    *,
    base_path: Path,
    run_id: str,
    market: str,
    market_date: str,
    put_rows: list[dict[str, Any]],
    call_rows: list[dict[str, Any]],
    wheel_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    all_rows = [*put_rows, *call_rows, *wheel_rows]
    if not all_rows:
        return put_rows, call_rows, wheel_rows

    symbols = [
        canonical_symbol(row.get("symbol")) or _text(row.get("symbol")).upper()
        for row in all_rows
        if _text(row.get("symbol"))
    ]
    rv_meta_by_symbol = _load_readonly_symbol_rv_meta(
        base_path=base_path,
        run_id=run_id,
        market_date=market_date,
        symbols=symbols,
    )
    symbol_context_cache: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}

    def _context_for(symbol_canon: str) -> tuple[dict[str, Any], dict[str, Any]]:
        cached = symbol_context_cache.get(symbol_canon)
        if cached is not None:
            return cached
        rv_meta = rv_meta_by_symbol.get(symbol_canon) or {}
        atm_obs = load_atm_iv_observations(
            base_dir=base_path,
            symbol=symbol_canon,
            market=market,
            as_of_date=market_date,
        )
        base_fields: dict[str, Any] = {}
        if rv_meta or atm_obs:
            for key in _VOL_REGIME_PASSTHROUGH_KEYS:
                if key in rv_meta and rv_meta.get(key) is not None:
                    base_fields[key] = rv_meta.get(key)
            rv_dir = {
                "rv_direction_status": rv_meta.get("rv_direction_status") or "insufficient_history",
                "rv_20_60_ratio": rv_meta.get("rv_20_60_ratio"),
            }
            iv_dir = evaluate_atm_iv_direction(
                atm_obs,
                as_of_date=market_date,
                rv_60=rv_meta.get("realized_volatility_60"),
                rv_20_60_ratio=rv_meta.get("rv_20_60_ratio"),
            )
            vol_state = synthesize_vol_regime_state(
                rv_direction=rv_dir,
                iv_direction=iv_dir,
            )
            base_fields.update(iv_dir)
            base_fields.update(vol_state)
        terms = rv_meta.get("term_matched") if isinstance(rv_meta.get("term_matched"), Mapping) else {}
        pair = (base_fields, dict(terms))
        symbol_context_cache[symbol_canon] = pair
        return pair

    def _enrich_list(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in rows:
            copied = dict(row)
            canon = canonical_symbol(copied.get("symbol")) or _text(copied.get("symbol")).upper()
            if canon:
                base_fields, terms = _context_for(canon)
                for key, value in base_fields.items():
                    if copied.get(key) in (None, "") and value not in (None, ""):
                        copied[key] = value
                exp = _text(copied.get("expiration") or copied.get("expiration_ymd"))[:10]
                term_obs = terms.get(exp) if exp else None
                if isinstance(term_obs, Mapping):
                    for key in _RV_JUMP_PASSTHROUGH_KEYS:
                        if copied.get(key) in (None, "") and term_obs.get(key) not in (None, ""):
                            copied[key] = term_obs.get(key)
            out.append(copied)
        return out

    return _enrich_list(put_rows), _enrich_list(call_rows), _enrich_list(wheel_rows)


def _candidate_events(actions: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    from domain.domain.daily_decision_brief import build_daily_brief_action_id

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for action in actions:
        if _text(action.get("action_type")) != "open_candidate":
            continue
        risk = action.get("event_risk")
        if not isinstance(risk, Mapping):
            continue
        action_id = build_daily_brief_action_id(action)
        for event in risk.get("events") or []:
            if not isinstance(event, Mapping):
                continue
            event_id = _text(event.get("event_id"))
            identity = (action_id, event_id)
            if not event_id or identity in seen:
                continue
            seen.add(identity)
            out.append(
                {
                    **dict(event),
                    "symbol": _text(action.get("symbol")).upper(),
                    "candidate_action_id": action_id,
                    "strategy_family": _text(action.get("strategy_family")).lower(),
                    "contract_symbol": _text(action.get("contract_symbol")).upper(),
                    "strategy_group_id": _text(action.get("strategy_group_id")),
                }
            )
    return out


def _append_prefetch_gaps(prefetch: Mapping[str, Any], *, market: str, data_gaps: list[dict[str, Any]]) -> None:
    if not prefetch:
        return
    symbols = prefetch.get("symbols")
    results = prefetch.get("results")
    result_map = results if isinstance(results, Mapping) else {}
    failed_symbols: set[str] = set()
    if isinstance(symbols, Mapping):
        symbol_items = [
            {"symbol": symbol, **dict(item)}
            for symbol, item in symbols.items()
            if isinstance(item, Mapping)
        ]
    elif isinstance(symbols, list):
        symbol_items = [
            dict(item)
            for item in symbols
            if isinstance(item, Mapping)
        ]
    else:
        symbol_items = []
    for item in symbol_items:
        symbol = _text(item.get("symbol")).upper()
        if symbol_market(symbol) != market:
            continue
        status = _text(
            item.get("status") or item.get("source_status")
        ).lower()
        if status and status not in {
            "ok",
            "ready",
            "success",
            "available",
            "completed",
            "cached",
            "fetched",
        }:
            failed_symbols.add(symbol)
            data_gaps.append(
                {
                    "scope": "symbol",
                    "market": market,
                    "symbol": symbol,
                    "reason": _text(
                        item.get("reason")
                        or item.get("message")
                        or result_map.get(symbol)
                        or status
                    ),
                    "source": "required_data_prefetch_summary",
                }
            )
    errors = int(_number(prefetch.get("errors")) or 0)
    summary = prefetch.get("summary")
    if errors <= 0 and isinstance(summary, Mapping):
        errors = int(_number(summary.get("errors")) or 0)
    if errors > 0 and not failed_symbols:
        data_gaps.append(
            {
                "scope": "prefetch",
                "market": market,
                "reason": "required_data_prefetch_errors",
                "count": errors,
            }
        )


def _append_strategy_status_gaps(
    index: Mapping[str, Any],
    *,
    run_id: str,
    account: str,
    market: str,
    data_gaps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    # The candidate bundle owner has already validated schema, hashes and scope.
    if not index:
        return []
    if (
        _text(index.get("run_id")) != run_id
        or _text(index.get("account")).lower() != account
        or not isinstance(index.get("items"), list)
    ):
        data_gaps.append(
            {
                "scope": "source",
                "kind": "strategy_scan_status_index",
                "reason": "strategy_scan_status_index_invalid",
            }
        )
        return []
    relevant: list[dict[str, Any]] = []
    for raw in index.get("items") or []:
        if not isinstance(raw, Mapping):
            continue
        item = dict(raw)
        if _text(item.get("market")).upper() != market:
            continue
        symbol = _text(item.get("symbol")).upper()
        family = _text(item.get("strategy_family")).lower()
        status = _text(item.get("status")).lower()
        if not symbol or not family:
            continue
        relevant.append(item)
        scope = {
            "scope": "strategy", "market": market, "symbol": symbol,
            "strategy_family": family,
            **{key: item[key] for key in ("direction", "candidate_owner") if item.get(key)},
        }
        if item.get("candidate_owner") == "opening":
            scope["direction"] = item.get("strategy_mode")
        coverage = item.get("required_data_coverage")
        if isinstance(coverage, Mapping) and not any(
            gap.get("symbol") == symbol and gap.get("strategy_family") == family
            and gap.get("required_data_coverage") == coverage
            and all(gap.get(key) == scope.get(key) for key in ("direction", "candidate_owner"))
            for gap in data_gaps
        ):
            data_gaps.append({
                **scope, "severity": "warning", "actionable": False,
                "reason": "opening_candidate_strategy_partial_data",
                "reason_code": "required_data_partial_coverage",
                "required_data_coverage": dict(coverage),
            })
        if status in {"completed", "not_applicable"}:
            if _text(item.get("reason")) != "partial_data":
                continue
            # Owner contract/branch gaps are narrower than the aggregate status.
            if any(
                gap.get("symbol") == symbol and gap.get("strategy_family") == family
                and all(gap.get(key) == scope.get(key) for key in ("direction", "candidate_owner"))
                for gap in data_gaps
            ):
                continue
            data_gaps.append({**scope, "severity": "warning", "actionable": False,
                              "reason": "opening_candidate_strategy_partial_data"})
            continue
        if any(
            gap.get("symbol") == symbol and gap.get("strategy_family") == family
            and gap.get("wheel_branch_id")
            and all(gap.get(key) == scope.get(key) for key in ("direction", "candidate_owner"))
            for gap in data_gaps
        ):
            continue
        data_gaps.append({
            **scope, "reason": _text(item.get("reason") or "strategy_scan_status_invalid"),
            "source_status_path": _text(item.get("source_status_path")),
        })
    return relevant



def _account_result_view(result: AccountResult | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(result, Mapping):
        return {
            "ran_scan": bool(result.get("ran_scan")),
            "decision_reason": _text(result.get("decision_reason") or result.get("reason")),
        }
    return {
        "ran_scan": bool(getattr(result, "ran_scan", False)),
        "decision_reason": _text(getattr(result, "decision_reason", "")),
    }


def _market_timezone(config: Mapping[str, Any], market: str) -> str:
    schedule = config.get("schedule")
    if isinstance(schedule, Mapping) and _text(schedule.get("timezone")):
        return _text(schedule.get("timezone"))
    return _MARKET_TIMEZONES.get(market, "UTC")


def _valid_until_utc(config: Mapping[str, Any], market: str, now_market: datetime) -> datetime:
    schedule = config.get("schedule")
    schedule_map = dict(schedule) if isinstance(schedule, Mapping) else {}
    window = schedule_map.get("run_window")
    window_map = dict(window) if isinstance(window, Mapping) else {}
    end = _parse_hhmm(window_map.get("end"), default=time(16, 0))
    local = datetime.combine(now_market.date(), end, tzinfo=now_market.tzinfo)
    return local.astimezone(timezone.utc)


def _latest_as_of(*sources: Mapping[str, Any], fallback: datetime) -> datetime:
    parsed = [
        item
        for source in sources
        for key in ("as_of_utc", "generated_at_utc", "updated_at_utc")
        if (item := _parse_datetime(source.get(key))) is not None
    ]
    return max(parsed) if parsed else fallback


def _strategy_summary(
    *,
    actionability: str,
    blockers: list[str],
    actions: list[dict[str, Any]],
    candidates: Mapping[str, list[dict[str, Any]]],
    data_gaps: list[dict[str, Any]],
) -> str:
    if actionability == "blocked":
        return "日报阻塞：" + "；".join(blockers)
    active = sum(1 for item in actions if item.get("state") == "active")
    summary = (
        f"有效行动 {active} 条；候选证据：CSP {len(candidates.get('sell_put') or [])}，"
        f"CC {len(candidates.get('covered_call') or [])}"
    )
    if "wheel" in candidates:
        summary += f"，Wheel {len(candidates['wheel'])}"
    if data_gaps:
        summary += f"；数据缺口 {len(data_gaps)} 条"
    return summary + "。"


def _dedupe_gaps(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        safe = _json_safe(item)
        correlation = (
            _text(safe.get("market")).upper(),
            _text(safe.get("symbol")).upper(),
            _text(safe.get("strategy_family")).lower(),
            _text(safe.get("reason")).lower(),
            *(_text(safe.get(key)) for key in ("scope", "direction", "candidate_owner", "variant", "contract_symbol", "expiration", "rv_reason", "wheel_branch_id")),
        )
        key = (
            repr(correlation)
            if correlation[1] and correlation[3]
            else repr(sorted(safe.items(), key=lambda pair: pair[0]))
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(safe)
    return out


def _dedupe_source_artifacts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        key = (_text(item.get("kind")), _text(item.get("path")))
        merged[key] = _json_safe(item)
    return [merged[key] for key in sorted(merged)]


def _source_path(run_account_dir: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(run_account_dir.resolve()).as_posix()
    except ValueError:
        return path.name


def _count_jsonl_rows(path: Path) -> int:
    try:
        return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        return 0


def _parse_hhmm(value: Any, *, default: time) -> time:
    text = _text(value)
    if not text:
        return default
    try:
        hour, minute = text.split(":", 1)
        return time(hour=int(hour), minute=int(minute))
    except (TypeError, ValueError):
        return default


def _parse_datetime(value: Any) -> datetime | None:
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _coerce_utc(value: datetime | None) -> datetime:
    parsed = value or datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and not math.isfinite(value):
        return ""
    return str(value).strip()


__all__ = ["assemble_daily_decision_brief", "assemble_daily_decision_briefs"]


def _display_exchange_rates(option_positions_context: Mapping[str, Any], portfolio_context: Mapping[str, Any]) -> tuple[dict[str, Any], bool, str]:
    option_fx = option_positions_context.get("exchange_rates")
    portfolio_fx = portfolio_context.get("exchange_rates")
    option_hash = (option_positions_context.get("prepared_authority") or {}).get("run_fx_snapshot_sha256") if isinstance(option_positions_context.get("prepared_authority"), Mapping) else None
    portfolio_hash = portfolio_context.get("fx_snapshot_sha256")
    fx_mismatch = bool(option_hash or portfolio_hash) and option_hash != portfolio_hash
    if isinstance(option_fx, Mapping) and isinstance(portfolio_fx, Mapping):
        option_pairs = option_fx.get("pairs")
        portfolio_pairs = portfolio_fx.get("pairs")
        if isinstance(option_pairs, Mapping) and isinstance(portfolio_pairs, Mapping):
            for pair in ("USDCNY", "HKDCNY"):
                for field in ("rate", "source", "quote_at_utc", "observed_at_utc"):
                    left = option_pairs.get(pair) if isinstance(option_pairs.get(pair), Mapping) else {}
                    right = portfolio_pairs.get(pair) if isinstance(portfolio_pairs.get(pair), Mapping) else {}
                    if left.get(field) != right.get(field):
                        fx_mismatch = True
    raw_fx = option_fx if isinstance(option_fx, Mapping) and isinstance(option_fx.get("pairs"), Mapping) else portfolio_fx
    display_fx = project_exchange_rate_snapshot(raw_fx, purpose="display") if isinstance(raw_fx, Mapping) and not fx_mismatch else {}
    return display_fx, fx_mismatch, "" if fx_mismatch else option_hash or portfolio_hash or ""
