from __future__ import annotations
from domain.domain.symbol_identity import canonical_symbol
from domain.domain.wheel.config import resolve_wheel_symbol_policy, WHEEL_POLICY_FIELDS, WHEEL_CALL_DEFAULTS, WHEEL_PUT_DEFAULTS

import logging
import os
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.fee_calc import (
    FUTU_HK_FEE_SCHEDULE_URL,
    FUTU_US_FEE_SCHEDULE_URL,
    calc_futu_stock_fee,
)
from domain.domain.engine import (
    CandidateCalculationError,
    calculate_opening_candidate_metrics,
    evaluate_opening_candidate_policy,
)
from domain.domain.wheel import (
    build_wheel_call_rank_key,
    build_wheel_put_rank_key,
    evaluate_wheel_call_candidate,
    evaluate_wheel_put_candidate,
    project_wheel_coverage,
)
from src.application.candidate_models import CandidateBaseValues, CandidateContractInput
from src.application.candidate_scanning import (
    candidate_diagnostics_from_decisions,
    _EVIDENCE_UNAVAILABLE_REASONS,
    REJECT_CONTRACT_INELIGIBLE,
    CandidateScanConfig,
    CandidateScanDependencies,
    evidence_summary_from_decisions,
    project_evidence_scan_status,
    run_candidate_scan,
)
from src.application.required_data_coverage import covered_required_data_frame
from src.application.required_data_snapshot import (
    FrozenRequiredDataBatch,
    FrozenRequiredDataUnavailable,
    assert_required_data_discovery_scope,
)
from src.application.short_vol_risk_context import enrich_short_vol_contract_cny_fields


def _stock_rows(read_model: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    projection = read_model.get("assigned_stock_projection")
    projection = projection if isinstance(projection, Mapping) else {}
    rows = projection.get("_all_assigned_stock_lots") or []
    return {
        str(row.get("stock_lot_id") or "").strip(): dict(row)
        for row in rows
        if isinstance(row, Mapping) and str(row.get("stock_lot_id") or "").strip()
    }


def _fee_total(stock: Mapping[str, Any], prefix: str) -> float | None:
    evidence = stock.get("fee_evidence")
    if not isinstance(evidence, list):
        return None
    total = 0.0
    matched = False
    for raw in evidence:
        if not isinstance(raw, Mapping):
            continue
        component = str(raw.get("component") or "")
        if not component.startswith(prefix) or "option_fee" not in component:
            continue
        if str(raw.get("basis") or "") not in {"actual", "estimated"}:
            return None
        try:
            total += float(raw.get("amount"))
        except (TypeError, ValueError):
            return None
        matched = True
    return total if matched else 0.0


def _batch_economics(batch: Mapping[str, Any], stock: Mapping[str, Any]) -> dict[str, Any]:
    put_fees = _fee_total(stock, "put_")
    call_fees = _fee_total(stock, "covered_call_")
    try:
        realized_put = float(stock.get("option_premium_attribution")) - float(put_fees)
        realized_calls = float(stock.get("covered_call_realized_pnl")) - float(call_fees)
        realized_stock = float(stock.get("assigned_stock_realized_pnl"))
    except (TypeError, ValueError):
        realized_put = realized_calls = realized_stock = None
    return {
        **dict(batch),
        "remaining_stock_cost_basis": stock.get("remaining_stock_cost_basis"),
        "realized_sell_put_net_pnl": realized_put,
        "realized_prior_call_net_pnl": realized_calls,
        "realized_prior_stock_sale_net_pnl": realized_stock,
        "currency": stock.get("currency"),
        "broker": stock.get("broker"),
    }


def _normalize_optional_input_root(value: Path | str | None) -> Path | None:
    if value is None:
        return None
    if isinstance(value, Path):
        return value.resolve()
    text = str(value).strip()
    return Path(text).resolve() if text else None


def _frozen_entry_input_root(
    entry: Mapping[str, Any],
    manifest: Mapping[str, Any] | None = None,
) -> Path | None:
    raw_root = str(entry.get("required_data_root") or "").strip()
    if raw_root:
        return Path(raw_root).resolve()
    manifest_path = str(entry.get("manifest_path") or "").strip()
    root_relpath = (
        str(manifest.get("required_data_root_relpath") or "").strip()
        if isinstance(manifest, Mapping)
        else ""
    )
    if manifest_path and root_relpath:
        return (Path(manifest_path).parent / root_relpath).resolve()
    return None


def _mapping_input_root(snapshot: Mapping[str, Any]) -> Path | None:
    raw_root = snapshot.get("input_root") or snapshot.get("required_data_root")
    if isinstance(raw_root, (Path, str)):
        return _normalize_optional_input_root(raw_root)
    return None


def _resolve_snapshot_frames_and_roots(
    snapshot: FrozenRequiredDataBatch | Mapping[str, Any],
    symbols: list[str],
    *,
    input_root: Path | str | None = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, str], dict[str, Path | None]]:
    explicit_root = _normalize_optional_input_root(input_root)
    if isinstance(snapshot, FrozenRequiredDataBatch):
        frames: dict[str, pd.DataFrame] = {}
        unavailable: dict[str, str] = {}
        input_roots: dict[str, Path | None] = {}
        for symbol in symbols:
            try:
                entry, csv_bytes = snapshot.resolve(symbol)
                assert_required_data_discovery_scope(entry, symbol=symbol)
                frame = pd.read_csv(BytesIO(csv_bytes), converters={field: str for field in ("multiplier", "chain_multiplier", "snapshot_multiplier")})
                coverage = entry.get("required_data_coverage")
                frames[symbol] = covered_required_data_frame(frame, coverage)
                if coverage and coverage.get("status") == "partial":
                    frames[symbol].attrs["required_data_coverage"] = coverage
                input_roots[symbol] = _frozen_entry_input_root(entry, snapshot.manifest) or explicit_root
            except (FrozenRequiredDataUnavailable, pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeDecodeError) as exc:
                unavailable[symbol] = getattr(exc, "reason", "required_data_invalid")
        return frames, unavailable, input_roots
    supplied = snapshot.get("frames") if isinstance(snapshot, Mapping) else None
    supplied = supplied if isinstance(supplied, Mapping) else snapshot
    frames = {
        (canonical_symbol(symbol) or str(symbol or "").strip().upper()): frame.copy()
        for symbol, frame in supplied.items()
        if isinstance(frame, pd.DataFrame)
    }
    resolved_root = explicit_root or (_mapping_input_root(snapshot) if isinstance(snapshot, Mapping) else None)
    return (
        frames,
        {symbol: "symbol_entry_missing" for symbol in symbols if symbol not in frames},
        {symbol: resolved_root for symbol in symbols if symbol in frames},
    )


def _frames_from_snapshot(
    snapshot: FrozenRequiredDataBatch | Mapping[str, Any],
    symbols: list[str],
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    frames, unavailable, _ = _resolve_snapshot_frames_and_roots(snapshot, symbols)
    return frames, unavailable


def _coverage_fields(frames: Mapping[str, pd.DataFrame], symbol: str) -> dict[str, Any]:
    frame = frames.get(symbol)
    coverage = frame.attrs.get("required_data_coverage") if frame is not None else None
    return {"required_data_coverage": coverage} if coverage else {}


def _wheel_evaluation_diagnostics(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project the Wheel economics owner's reasons through the same summary contract."""
    return candidate_diagnostics_from_decisions([
        {"accepted": False, "contract_symbol": item.get("contract_symbol"), "normalized_input": item,
         "rejects": [{"reason": "evidence_unavailable", "metric_value": {"reason_codes": item["reason_codes"]}}]}
        for item in candidates
    ])


def _scope_coverage(
    scopes: list[dict[str, Any]], frames: Mapping[str, pd.DataFrame],
) -> list[dict[str, Any]]:
    for scope in scopes:
        fields = _coverage_fields(frames, str(scope.get("symbol") or ""))
        if fields:
            scope.update(fields)
            if scope.get("status") == "completed":
                scope["reason_code"] = "partial_data"
    return scopes


def _candidate_universe(
    *,
    direction: str,
    symbols: list[str],
    frames: Mapping[str, pd.DataFrame],
    input_root: Path | None,
    exchange_rate_converter: Any,
    decision_time_ms: int,
    policy: Mapping[str, Any],
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    decisions: list[dict[str, Any]] = []
    calculation_rejection: dict[str, Any] | None = None

    def compute(contract: CandidateContractInput) -> dict[str, Any] | None:
        nonlocal calculation_rejection
        calculation_rejection = None
        try:
            return calculate_opening_candidate_metrics(
                contract.to_gate_payload(),
                mode=direction,
                avg_cost=None,
                now_utc=datetime.fromtimestamp(
                    decision_time_ms / 1000,
                    tz=timezone.utc,
                ),
            )
        except CandidateCalculationError as exc:
            calculation_rejection = exc.to_payload()
            return None

    def build(
        contract: CandidateContractInput,
        base: CandidateBaseValues,
        metrics: dict[str, Any],
    ) -> dict[str, Any]:
        payload = contract.to_gate_payload()
        payload.update(metrics)
        payload.update(
            enrich_short_vol_contract_cny_fields(
                payload,
                exchange_rate_converter=exchange_rate_converter,
            )
        )
        payload.update(
            {
                "dte": base.dte,
                "strike": base.strike,
                "open_interest": base.open_interest,
                "volume": base.volume,
                "covered_contracts_available": 1,
                "max_new_contracts": 1,
            }
        )
        return payload

    # Never fall back to process cwd; when no frozen input_root is supplied,
    # direct the scanner at os.devnull so cwd earnings files are never read.
    effective_input_root = input_root if input_root is not None else Path(os.devnull)
    universe = run_candidate_scan(
        config=CandidateScanConfig(
            mode=direction,
            symbols=symbols,
            input_root=effective_input_root,
            min_dte=int(policy["min_dte"]),
            max_dte=int(policy["max_dte"]),
            min_strike=None,
            max_strike=None,
            min_open_interest=float(policy["min_open_interest"]),
            min_volume=float(policy["min_volume"]),
            max_spread_ratio=None,
            min_annualized_net_return=None,
            min_net_income=0,
            required_data_frames=frames,
        ),
        deps=CandidateScanDependencies(
            compute_metrics_fn=compute,
            build_row_fn=build,
            metric_reject_reason_fn=lambda _contract: calculation_rejection,
        ),
        calculation_decision_sink_fn=decisions.extend,
    )
    if input_root is None and not universe.empty:
        reason = "earnings_calendar_input_root_unavailable"
        universe["earnings_evidence_status"] = "data_unavailable"
        universe["earnings_reason_code"] = reason
        universe["earnings_hard_coverage_status"] = "unavailable"
        universe["earnings_hard_reason_codes"] = pd.Series(
            [[reason] for _ in range(len(universe))],
            index=universe.index,
            dtype=object,
        )
        universe["earnings_snapshot_hash"] = pd.Series(
            [None] * len(universe),
            index=universe.index,
            dtype=object,
        )
        universe["earnings_artifact_path"] = pd.Series(
            [None] * len(universe),
            index=universe.index,
            dtype=object,
        )
        universe["earnings_error"] = pd.Series(
            [None] * len(universe),
            index=universe.index,
            dtype=object,
        )
    return universe, decisions


def _scan_symbols(
    *, direction: str, symbols: list[str], frames: Mapping[str, pd.DataFrame],
    unavailable_symbols: Mapping[str, str], converter: Any, decision_time_ms: int,
    policy: Mapping[str, Any],
    input_roots: Mapping[str, Path | None] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]], list[dict[str, Any]], set[str]]:
    candidates_by_symbol = {}
    decisions_by_symbol = {}
    calculation_decisions = []
    failed_symbols = set()
    for symbol in symbols:
        symbol_policy = _direction_policy(policy, direction, symbol)
        if symbol in unavailable_symbols:
            continue
        try:
            symbol_input_root = input_roots.get(symbol) if input_roots is not None else None
            universe, decisions = _candidate_universe(
                direction=direction, symbols=[symbol], frames=frames,
                input_root=symbol_input_root, exchange_rate_converter=converter,
                decision_time_ms=int(decision_time_ms), policy=symbol_policy,
            )
            accepted = []
            policy_decisions = []
            for candidate in universe.to_dict("records"):
                decision = _common_policy_decision(candidate, direction=direction, policy=symbol_policy)
                decision["_wheel_policy_stage"] = 1
                policy_decisions.append(decision)
                if decision["accepted"]:
                    accepted.append(candidate)
        except Exception:
            logging.getLogger(__name__).exception("Wheel %s scan failed for %s", direction, symbol)
            failed_symbols.add(symbol)
            continue
        candidates_by_symbol[symbol] = accepted
        decisions_by_symbol[symbol] = [*decisions, *policy_decisions]
        calculation_decisions.extend(decisions)
    return candidates_by_symbol, decisions_by_symbol, calculation_decisions, failed_symbols


def _exit_fee_fact(
    *,
    stock: Mapping[str, Any],
    candidate: Mapping[str, Any],
    shares: int,
    fee_context: Any,
) -> dict[str, Any]:
    custom = fee_context.get("stock_exit_fee_fact_fn") if isinstance(fee_context, Mapping) else None
    if callable(custom):
        return dict(custom(stock, candidate, shares))
    currency = str(stock.get("currency") or "").strip().upper()
    try:
        amount = calc_futu_stock_fee(
            currency,
            float(candidate.get("strike")),
            shares=shares,
            is_sell=True,
        )
    except (TypeError, ValueError):
        return {
            "component": "wheel_projected_stock_exit_fee",
            "basis": "missing",
            "amount": 0.0,
            "reason": "projected_stock_exit_fee_unavailable",
        }
    return {
        "component": "wheel_projected_stock_exit_fee",
        "basis": "estimated",
        "amount": amount,
        "source": FUTU_HK_FEE_SCHEDULE_URL if currency == "HKD" else FUTU_US_FEE_SCHEDULE_URL,
        "reason": "projected_stock_exit_fee_formula",
    }


def _assignment_fee_fact(
    *,
    branch: Mapping[str, Any],
    candidate: Mapping[str, Any],
    shares: int,
    fee_context: Any,
) -> dict[str, Any]:
    custom = (
        fee_context.get("stock_assignment_fee_fact_fn")
        if isinstance(fee_context, Mapping)
        else None
    )
    if callable(custom):
        return dict(custom(branch, candidate, shares))
    currency = str(branch.get("currency") or candidate.get("currency") or "").strip().upper()
    try:
        amount = calc_futu_stock_fee(
            currency,
            float(candidate.get("strike")),
            shares=shares,
            is_sell=False,
        )
    except (TypeError, ValueError):
        return {
            "component": "wheel_projected_stock_assignment_fee",
            "basis": "missing",
            "amount": 0.0,
            "reason": "projected_stock_assignment_fee_unavailable",
        }
    return {
        "component": "wheel_projected_stock_assignment_fee",
        "basis": "estimated",
        "amount": amount,
        "currency": currency,
        "source": FUTU_HK_FEE_SCHEDULE_URL if currency == "HKD" else FUTU_US_FEE_SCHEDULE_URL,
        "reason": "projected_stock_assignment_fee_formula",
    }


def _direction_policy(wheel_config: Mapping[str, Any], direction: str, symbol: str) -> dict[str, Any]:
    if any(key in wheel_config for key in ("wheel", "call", "put", "overrides", "accounts", "activation_by_account")):
        return resolve_wheel_symbol_policy(wheel_config, symbol=symbol, direction=direction)
    defaults = WHEEL_CALL_DEFAULTS if direction == "call" else WHEEL_PUT_DEFAULTS
    return {**defaults, **{key: wheel_config[key] for key in WHEEL_POLICY_FIELDS if key in wheel_config}}


def _policy_rejections(decisions, *, stage, policy):
    groups = {}
    for decision in decisions:
        if stage == 1:
            if decision.get("accepted") is not False or not decision.get("_wheel_policy_stage"):
                continue
            details = decision.get("rejects") or decision.get("reasons") or []
        else:
            if decision.get("wheel_candidate_status") != "rejected":
                continue
            details = [{"rule": rule} for rule in decision.get("reason_codes", [])]
        for detail in details:
            if not isinstance(detail, Mapping):
                detail = {"rule": str(detail)}
            rule = detail.get("rule") or detail.get("reason") or detail.get("reason_code")
            if not rule or (stage == 1 and (rule in _EVIDENCE_UNAVAILABLE_REASONS or rule == REJECT_CONTRACT_INELIGIBLE)):
                continue
            threshold = detail.get("threshold")
            actual = detail.get("metric_value")
            if stage == 2:
                if str(rule).endswith("abs_delta_below_min"):
                    threshold = policy["min_abs_delta"]
                    actual = abs(float(decision["delta"]))
                elif str(rule).endswith("abs_delta_above_max"):
                    threshold = policy["max_abs_delta"]
                    actual = abs(float(decision["delta"]))
                elif rule == "wheel_call_strike_below_cost_floor":
                    threshold = decision.get("allocated_remaining_stock_cost_basis")
                    actual = decision.get("projected_remaining_stock_sale_net_pnl_at_strike")
                    if actual is not None and threshold is not None:
                        actual += threshold
                elif rule == "wheel_put_principal_anchor_exceeded":
                    threshold = decision.get("allocated_prior_stock_sale_net_proceeds")
                    actual = decision.get("projected_assignment_total")
                elif rule in {"wheel_call_strike_below_spot", "wheel_put_strike_above_spot"}:
                    threshold, actual = decision.get("spot"), decision.get("strike")
            key = (str(rule), canonical_sha256(threshold))
            group = groups.setdefault(key, {"stage": stage, "rule": str(rule), "threshold": threshold,
                                           "_contracts": set(), "sample": {}})
            contract = str(decision.get("contract_symbol") or decision.get("candidate_id") or "")
            group["_contracts"].add(contract)
            if not group["sample"]:
                group["sample"] = {"contract_symbol": contract, "actual": actual}
    return [{**{k: v for k, v in group.items() if k != "_contracts"},
             "contract_count": len(group["_contracts"])} for _, group in sorted(groups.items())]


def _branch_capacity_reason(branch: Mapping[str, Any]) -> str | None:
    coverage = project_wheel_coverage(branch, for_scan=True)
    if coverage["status"] in {"unavailable", "overallocated"}:
        return next(iter(coverage["reason_codes"]), "coverage_quantity_unavailable")
    if not coverage["available_shares"]:
        return "wheel_capacity_fully_committed_or_reserved"
    return None


def _branch_gate_reason(branch: Mapping[str, Any]) -> str | None:
    gate = str(branch.get("monitoring_gate") or "disabled").strip().lower()
    if gate == "enabled":
        return None
    if gate == "config_mismatch":
        return "wheel_config_mismatch"
    return "wheel_disabled"


def _branch_evidence_reason(branch: Mapping[str, Any]) -> str | None:
    return next(iter(sorted(branch.get("reason_codes") or [])), None)


def _common_policy_decision(
    candidate: Mapping[str, Any],
    *,
    direction: str,
    policy: Mapping[str, Any],
) -> dict[str, Any]:
    return evaluate_opening_candidate_policy(
        dict(candidate),
        mode=direction,
        min_dte=int(policy["min_dte"]),
        max_dte=int(policy["max_dte"]),
        min_annualized_return=float(policy["min_annualized_net_premium_return"]),
        min_net_premium_cny=float(policy["min_net_premium_cny"]),
        min_iv_rv_ratio=float(policy["min_iv_rv_ratio"]),
        min_iv_minus_rv=float(policy["min_iv_minus_rv"]),
        max_spread_ratio=float(policy["max_spread_ratio"]),
        max_abs_delta=None,  # Wheel owns its existing direction-specific delta bounds.
        require_earnings_evidence=False,
        reject_known_earnings=False,
        apply_default_call_strike_cap=False,
    )


def run_wheel_call_scan(
    wheel_read_model: Mapping[str, Any],
    wheel_config: Mapping[str, Any],
    required_data_snapshot: FrozenRequiredDataBatch | Mapping[str, Any],
    coverage_fact: Mapping[str, Any],
    fee_context: Any,
    *,
    decision_time_ms: int,
    input_root: Path | str | None = None,
) -> dict[str, Any]:
    """Build Wheel Call candidates from one already-frozen required-data batch."""

    account = str(wheel_read_model.get("account") or "").strip().lower()
    branch_rows = wheel_read_model.get("wheel_branches") or wheel_read_model.get("batches") or []
    batches = [
        dict(row)
        for row in branch_rows
        if isinstance(row, Mapping)
        and str(row.get("direction") or "call").strip().lower() == "call"
    ]
    if not batches:
        return {"account": account, "scope_results": [], "raw_candidates": {}, "capacity_claims": []}

    stocks = _stock_rows(wheel_read_model)

    def account_capacity(branch: Mapping[str, Any]) -> Mapping[str, Any]:
        symbol = (canonical_symbol(branch.get("symbol")) or str(branch.get("symbol") or "").strip().upper())
        fact = coverage_fact.get(symbol)
        return fact if isinstance(fact, Mapping) and fact.get("account") == account and fact.get("symbol") == symbol else {}

    def capacity_reason(branch: Mapping[str, Any]) -> str | None:
        reason = _branch_capacity_reason(branch)
        if reason:
            return reason
        fact = account_capacity(branch)
        if fact.get("status") == "available" and int(fact["shares_available_for_cover"]) <= 0:
            return fact.get("reason") or "share_capacity_insufficient"
        return None

    scan_batches = [
        row
        for row in batches
        if row.get("lifecycle_status") == "active"
        and row.get("integrity_status") == "trusted"
        and capacity_reason(row) is None
        and _branch_gate_reason(row) is None
        and _branch_evidence_reason(row) is None
    ]
    symbols = sorted({(canonical_symbol(row.get("symbol")) or str(row.get("symbol") or "").strip().upper()) for row in scan_batches})
    frames, unavailable_symbols, input_roots = _resolve_snapshot_frames_and_roots(
        required_data_snapshot, symbols, input_root=input_root,
    )
    converter = fee_context.get("exchange_rate_converter") if isinstance(fee_context, Mapping) else fee_context
    common_candidates_by_symbol, decisions_by_symbol, calculation_decisions, failed_symbols = _scan_symbols(
        direction="call", symbols=symbols, frames=frames,
        unavailable_symbols=unavailable_symbols, converter=converter,
        decision_time_ms=decision_time_ms, policy=wheel_config,
        input_roots=input_roots,
    )
    scopes: list[dict[str, Any]] = []
    raw_by_batch: dict[str, list[dict[str, Any]]] = {}
    claims: list[dict[str, Any]] = []
    for raw_batch in batches:
        lot_id = str(raw_batch.get("stock_lot_id") or "")
        wheel_branch_id = str(raw_batch.get("wheel_branch_id") or lot_id)
        symbol = (canonical_symbol(raw_batch.get("symbol")) or str(raw_batch.get("symbol") or "").strip().upper())
        policy = _direction_policy(wheel_config, "call", symbol)
        base_scope = {
            "scope": "strategy",
            "account": account,
            "symbol": symbol,
            "direction": "call",
            "wheel_branch_id": wheel_branch_id,
            "stock_lot_id": lot_id,
            "strategy_family": "wheel",
            "strategy_mode": "wheel",
            "candidate_owner": "wheel",
            "batch_generation_hash": raw_batch.get("batch_generation_hash"),
            "projection_hash": raw_batch.get("projection_hash"),
            "candidate_count": 0,
        }
        if raw_batch.get("lifecycle_status") == "pending_decision":
            raw_by_batch[lot_id] = []
            scopes.append(
                {
                    **base_scope,
                    "status": "not_applicable",
                    "reason_code": "wheel_pending_decision",
                }
            )
            continue
        if raw_batch.get("lifecycle_status") != "active":
            continue
        if raw_batch.get("integrity_status") != "trusted":
            scopes.append({**base_scope, "status": "failed", "reason_code": next(iter(sorted(raw_batch.get("reason_codes") or [])), "wheel_integrity_conflict")})
            continue
        gate_reason = _branch_gate_reason(raw_batch)
        if gate_reason is not None:
            scopes.append({**base_scope, "status": "not_applicable", "reason_code": gate_reason})
            continue
        if capacity_reason(raw_batch) is not None:
            scopes.append({**base_scope, "status": "not_applicable", "reason_code": capacity_reason(raw_batch)})
            continue
        evidence_reason = _branch_evidence_reason(raw_batch)
        if evidence_reason is not None:
            scopes.append({**base_scope, "status": "unavailable", "reason_code": evidence_reason})
            continue
        if symbol in unavailable_symbols:
            scopes.append({**base_scope, "status": "unavailable", "reason_code": unavailable_symbols[symbol]})
            continue
        if symbol in failed_symbols:
            scopes.append({**base_scope, "status": "failed", "reason_code": "wheel_scan_failed"})
            continue
        claim_start = len(claims)
        try:
            stock = stocks.get(lot_id)
            if stock is None:
                scopes.append({**base_scope, "status": "unavailable", "reason_code": "assigned_stock_lot_unavailable"})
                continue
            base_scope.update(effective_policy=dict(policy),
                              policy_rejections=_policy_rejections(decisions_by_symbol.get(symbol, []), stage=1, policy=policy))
            batch = _batch_economics(raw_batch, stock)
            stage_two_decisions = []
            evaluated: list[tuple[dict[str, Any], dict[str, Any], int, int, dict[str, Any]]] = []

            def evaluate_grant(candidate, multiplier, grant):
                fee = _exit_fee_fact(
                    stock=stock, candidate=candidate, shares=grant * multiplier,
                    fee_context=fee_context,
                )
                return evaluate_wheel_call_candidate(batch, candidate, policy, fee, grant)


            unavailable_candidates: list[dict[str, Any]] = []
            data_unavailable = False
            for candidate in common_candidates_by_symbol.get(symbol, []):
                multiplier = 0
                try:
                    multiplier = int(float(candidate.get("multiplier") or 0))
                    shares = int(project_wheel_coverage(batch, for_scan=True)["available_shares"])
                    fact = account_capacity(raw_batch)
                    if fact.get("status") == "available":
                        shares = min(shares, int(fact["shares_available_for_cover"]))
                    contracts = shares // multiplier
                except (TypeError, ValueError, ZeroDivisionError):
                    contracts = 0
                if contracts <= 0:
                    continue
                full_evaluation = evaluate_grant(candidate, multiplier, contracts)
                item = dict(full_evaluation)
                stage_two_decisions.append(item)
                if item.get("wheel_candidate_status") == "data_unavailable":
                    data_unavailable = True
                    unavailable_candidates.append(item)
                    continue
                if not item.get("accepted"):
                    continue
                item["stock_lot_id"] = lot_id
                item["wheel_branch_id"] = wheel_branch_id
                item["direction"] = "call"
                item["capacity_status"] = "verified" if account_capacity(raw_batch).get("status") == "available" else "unverified"
                item["candidate_id"] = "wheel:" + canonical_sha256(
                    {
                        "wheel_branch_id": wheel_branch_id,
                        "direction": "call",
                        "contract_symbol": item.get("contract_symbol"),
                    }
                )[:24]
                item["rank_key"] = build_wheel_call_rank_key(item)
                evaluated.append((item, candidate, multiplier, contracts, full_evaluation))
            evaluated.sort(key=lambda entry: tuple((entry[0].get("rank_key") or {}).get("sort_tuple") or ()))
            ranked = [entry[0] for entry in evaluated]
            if evaluated:
                top, candidate, multiplier, requested, full_evaluation = evaluated[0]
                top["_grant_evaluations"] = {
                    str(grant): evaluate_grant(candidate, multiplier, grant)
                    for grant in range(1, requested)
                }
                top["_grant_evaluations"][str(requested)] = full_evaluation
            base_scope["policy_rejections"].extend(_policy_rejections(stage_two_decisions, stage=2, policy=policy))
            raw_by_batch[lot_id] = ranked
            evidence = evidence_summary_from_decisions(
                decisions=decisions_by_symbol.get(symbol, []),
                accepted_count=len(common_candidates_by_symbol.get(symbol, [])),
            )
            base_scope["candidate_diagnostics"] = [
                *candidate_diagnostics_from_decisions(decisions_by_symbol.get(symbol, [])),
                *_wheel_evaluation_diagnostics(unavailable_candidates),
            ]
            evidence_status, evidence_reason = project_evidence_scan_status(
                evidence=evidence,
                candidate_count=len(evaluated),
            )
            if evaluated:
                top = ranked[0]
                claims.append(
                    {
                        "claim_id": f"wheel:call:{wheel_branch_id}",
                        "strategy_family": "wheel",
                        "direction": "call",
                        "account": account,
                        "symbol": symbol,
                        "wheel_branch_id": wheel_branch_id,
                        "stock_lot_id": lot_id,
                        "candidate_id": top["candidate_id"],
                        "requested_contracts": int(top["contracts"]),
                        "requested_shares": int(top["candidate_covered_shares"]),
                        "multiplier": int(top["multiplier"]),
                        "assignment_at_ms": stock.get("assigned_at_ms"),
                    }
                )
                scopes.append(
                    {
                        **base_scope,
                        "status": "completed",
                        "reason_code": (
                            "partial_data"
                            if data_unavailable or evidence_reason == "partial_data"
                            else "candidates_found"
                        ),
                        "candidate_count": len(evaluated),
                    }
                )
            else:
                scopes.append({
                    **base_scope,
                    "status": "unavailable" if data_unavailable else evidence_status,
                    "reason_code": (
                        "wheel_candidate_data_unavailable"
                        if data_unavailable
                        else evidence_reason or "no_candidate"
                    ),
                })
        except Exception:
            logging.getLogger(__name__).exception("Wheel call branch failed: %s", lot_id)
            del claims[claim_start:]
            raw_by_batch.pop(lot_id, None)
            scopes.append({**base_scope, "status": "failed", "reason_code": "wheel_scan_failed"})
    return {
        "account": account,
        "scope_results": _scope_coverage(scopes, frames),
        "raw_candidates": raw_by_batch,
        "capacity_claims": claims,
        "calculation_decisions": calculation_decisions,
    }


def run_wheel_put_scan(
    wheel_read_model: Mapping[str, Any],
    wheel_config: Mapping[str, Any],
    required_data_snapshot: FrozenRequiredDataBatch | Mapping[str, Any],
    fee_context: Any,
    *,
    decision_time_ms: int,
    input_root: Path | str | None = None,
) -> dict[str, Any]:
    """Build Wheel Put candidates without assigning account cash per branch."""

    account = str(wheel_read_model.get("account") or "").strip().lower()
    branches = [
        dict(row)
        for row in wheel_read_model.get("wheel_branches") or []
        if isinstance(row, Mapping)
        and str(row.get("direction") or "").strip().lower() == "put"
    ]
    if not branches:
        return {
            "account": account,
            "scope_results": [],
            "raw_candidates": {},
            "capacity_claims": [],
        }

    scan_branches = [
        row
        for row in branches
        if row.get("lifecycle_status") == "active"
        and row.get("integrity_status") == "trusted"
        and _branch_capacity_reason(row) is None
        and _branch_gate_reason(row) is None
        and _branch_evidence_reason(row) is None
    ]
    symbols = sorted(
        {(canonical_symbol(row.get("symbol")) or str(row.get("symbol") or "").strip().upper()) for row in scan_branches}
    )
    frames, unavailable_symbols, input_roots = _resolve_snapshot_frames_and_roots(
        required_data_snapshot,
        symbols,
        input_root=input_root,
    )
    converter = (
        fee_context.get("exchange_rate_converter")
        if isinstance(fee_context, Mapping)
        else fee_context
    )
    common_candidates_by_symbol, decisions_by_symbol, calculation_decisions, failed_symbols = _scan_symbols(
        direction="put", symbols=symbols, frames=frames,
        unavailable_symbols=unavailable_symbols, converter=converter,
        decision_time_ms=decision_time_ms, policy=wheel_config,
        input_roots=input_roots,
    )
    scopes: list[dict[str, Any]] = []
    raw_by_branch: dict[str, list[dict[str, Any]]] = {}
    claims: list[dict[str, Any]] = []
    for branch in branches:
        branch_id = str(branch.get("wheel_branch_id") or "").strip()
        symbol = (canonical_symbol(branch.get("symbol")) or str(branch.get("symbol") or "").strip().upper())
        policy = _direction_policy(wheel_config, "put", symbol)
        base_scope = {
            "scope": "strategy",
            "account": account,
            "symbol": symbol,
            "direction": "put",
            "wheel_branch_id": branch_id,
            "strategy_family": "wheel",
            "strategy_mode": "wheel",
            "candidate_owner": "wheel",
            "batch_generation_hash": branch.get("batch_generation_hash"),
            "projection_hash": branch.get("projection_hash"),
            "candidate_count": 0,
        }
        if branch.get("lifecycle_status") == "pending_decision":
            raw_by_branch[branch_id] = []
            scopes.append(
                {
                    **base_scope,
                    "status": "not_applicable",
                    "reason_code": "wheel_pending_decision",
                }
            )
            continue
        if branch.get("lifecycle_status") != "active":
            continue
        if branch.get("integrity_status") != "trusted":
            scopes.append(
                {
                    **base_scope,
                    "status": "failed",
                    "reason_code": next(iter(sorted(branch.get("reason_codes") or [])), "wheel_integrity_conflict"),
                }
            )
            continue
        gate_reason = _branch_gate_reason(branch)
        if gate_reason is not None:
            scopes.append(
                {
                    **base_scope,
                    "status": "not_applicable",
                    "reason_code": gate_reason,
                }
            )
            continue
        if _branch_capacity_reason(branch) is not None:
            scopes.append(
                {
                    **base_scope,
                    "status": "not_applicable",
                    "reason_code": _branch_capacity_reason(branch),
                }
            )
            continue
        evidence_reason = _branch_evidence_reason(branch)
        if evidence_reason is not None:
            scopes.append(
                {
                    **base_scope,
                    "status": "unavailable",
                    "reason_code": evidence_reason,
                }
            )
            continue
        if symbol in unavailable_symbols:
            scopes.append(
                {
                    **base_scope,
                    "status": "unavailable",
                    "reason_code": unavailable_symbols[symbol],
                }
            )
            continue
        if symbol in failed_symbols:
            scopes.append({**base_scope, "status": "failed", "reason_code": "wheel_scan_failed"})
            continue
        claim_start = len(claims)
        try:
            base_scope.update(effective_policy=dict(policy),
                              policy_rejections=_policy_rejections(decisions_by_symbol.get(symbol, []), stage=1, policy=policy))
            try:
                requested_contracts = int(branch.get("remaining_contracts") or 0)
            except (TypeError, ValueError):
                requested_contracts = 0
            stage_two_decisions = []
            evaluated: list[tuple[dict[str, Any], dict[str, Any], int, int, dict[str, Any]]] = []

            def evaluate_grant(candidate, multiplier, grant):
                fee = _assignment_fee_fact(
                    branch=branch, candidate=candidate, shares=grant * multiplier,
                    fee_context=fee_context,
                )
                return evaluate_wheel_put_candidate(branch, candidate, policy, fee, grant)


            unavailable_candidates: list[dict[str, Any]] = []
            data_unavailable = requested_contracts <= 0
            for candidate in common_candidates_by_symbol.get(symbol, []):
                try:
                    multiplier = int(float(candidate.get("multiplier") or 0))
                except (TypeError, ValueError):
                    multiplier = 0
                available = (branch.get("coverage") or project_wheel_coverage(branch))["available_shares"]
                requested_contracts = int(available) // multiplier if multiplier > 0 and available is not None else 0
                if requested_contracts <= 0:
                    continue
                full_evaluation = evaluate_grant(candidate, multiplier, requested_contracts)
                item = dict(full_evaluation)
                stage_two_decisions.append(item)
                if item.get("wheel_candidate_status") == "data_unavailable":
                    data_unavailable = True
                    unavailable_candidates.append(item)
                    continue
                if not item.get("accepted"):
                    continue
                item.update(
                    {
                        "wheel_branch_id": branch_id,
                        "direction": "put",
                        "batch_generation_hash": branch.get(
                            "batch_generation_hash"
                        ),
                    }
                )
                item["candidate_id"] = "wheel:" + canonical_sha256(
                    {
                        "wheel_branch_id": branch_id,
                        "direction": "put",
                        "contract_symbol": item.get("contract_symbol"),
                    }
                )[:24]
                item["rank_key"] = build_wheel_put_rank_key(item)
                evaluated.append((item, candidate, multiplier, requested_contracts, full_evaluation))
            evaluated.sort(key=lambda entry: tuple((entry[0].get("rank_key") or {}).get("sort_tuple") or ()))
            ranked = [entry[0] for entry in evaluated]
            if evaluated:
                top, candidate, multiplier, requested, full_evaluation = evaluated[0]
                top["_grant_evaluations"] = {
                    str(grant): evaluate_grant(candidate, multiplier, grant)
                    for grant in range(1, requested)
                }
                top["_grant_evaluations"][str(requested)] = full_evaluation
            base_scope["policy_rejections"].extend(_policy_rejections(stage_two_decisions, stage=2, policy=policy))
            raw_by_branch[branch_id] = ranked
            evidence = evidence_summary_from_decisions(
                decisions=decisions_by_symbol.get(symbol, []),
                accepted_count=len(common_candidates_by_symbol.get(symbol, [])),
            )
            base_scope["candidate_diagnostics"] = [
                *candidate_diagnostics_from_decisions(decisions_by_symbol.get(symbol, [])),
                *_wheel_evaluation_diagnostics(unavailable_candidates),
            ]
            evidence_status, evidence_reason = project_evidence_scan_status(
                evidence=evidence,
                candidate_count=len(evaluated),
            )
            if evaluated:
                top = ranked[0]
                claims.append(
                    {
                        "claim_id": f"wheel:put:{branch_id}",
                        "strategy_family": "wheel",
                        "direction": "put",
                        "account": account,
                        "symbol": symbol,
                        "wheel_branch_id": branch_id,
                        "batch_generation_hash": branch.get(
                            "batch_generation_hash"
                        ),
                        "candidate_id": top["candidate_id"],
                        "requested_contracts": int(top["contracts"]),
                        "multiplier": int(top["multiplier"]),
                        "strike": float(top["strike"]),
                        "currency": str(top.get("currency") or "").strip().upper(),
                    }
                )
                scopes.append(
                    {
                        **base_scope,
                        "status": "completed",
                        "reason_code": (
                            "partial_data"
                            if data_unavailable or evidence_reason == "partial_data"
                            else "candidates_found"
                        ),
                        "candidate_count": len(evaluated),
                    }
                )
            else:
                scopes.append(
                    {
                        **base_scope,
                        "status": "unavailable" if data_unavailable else evidence_status,
                        "reason_code": (
                            "wheel_candidate_data_unavailable"
                            if data_unavailable
                            else evidence_reason or "no_candidate"
                        ),
                    }
                )
        except Exception:
            logging.getLogger(__name__).exception("Wheel put branch failed: %s", branch_id)
            del claims[claim_start:]
            raw_by_branch.pop(branch_id, None)
            scopes.append({**base_scope, "status": "failed", "reason_code": "wheel_scan_failed"})
    return {
        "account": account,
        "scope_results": _scope_coverage(scopes, frames),
        "raw_candidates": raw_by_branch,
        "capacity_claims": claims,
        "calculation_decisions": calculation_decisions,
    }


__all__ = ["run_wheel_call_scan", "run_wheel_put_scan"]
