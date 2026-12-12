from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, cast

import pandas as pd

from domain.domain.engine import (
    STAGE_INPUT_NORMALIZATION,
    build_candidate_decision,
)
from domain.domain.engine.candidate_engine import (
    REJECT_CONTRACT_INELIGIBLE,
    REJECT_EVIDENCE_UNAVAILABLE,
    REJECT_INPUT_INVALID,
    REJECT_INPUT_MISSING,
    REJECT_POLICY_REJECTED,
    REJECT_RISK_EARNINGS_UNAVAILABLE,
    REJECT_RISK_DELTA_UNAVAILABLE,
)
from domain.domain.insurance_underwriting import InsuranceUnderwritingConfig
from domain.domain.strategy_core import (
    ResolvedStrategy,
    decision_time_from_input,
    resolve_strategy,
    runtime_identity,
    validate_strategy_identity,
)
from domain.domain.symbol_identity import symbol_market
from src.infrastructure.futu_dataframe import futu_dataframe_records
from src.application.candidate_models import CandidateBaseValues, CandidateContractInput
from src.application.earnings_calendar import annotate_candidates_with_earnings_evidence
from src.application.required_data_coverage import required_data_candidate_coverage

_DEFINITIVE_CALCULATION_REASONS = frozenset({"net_premium_non_positive"})
_EVIDENCE_UNAVAILABLE_REASONS = frozenset({
    REJECT_EVIDENCE_UNAVAILABLE, REJECT_INPUT_INVALID, REJECT_INPUT_MISSING,
    REJECT_RISK_EARNINGS_UNAVAILABLE, REJECT_RISK_DELTA_UNAVAILABLE,
})
_DEFINITIVE_CONTRACT_EVIDENCE_REASONS = frozenset(
    {
        "option_multiplier_conflict",
        "option_non_standard",
        "option_type_mismatch",
    }
)


def resolve_scan_strategy(
    *, mode: str, cfg: InsuranceUnderwritingConfig, symbol: str,
    portfolio_ctx: dict[str, Any] | None = None, resolved_strategy: ResolvedStrategy | None = None,
) -> ResolvedStrategy | None:
    if resolved_strategy is None and not cfg.enabled:
        return None
    context = portfolio_ctx if isinstance(portfolio_ctx, dict) else {}
    filters = context.get("filters") if isinstance(context.get("filters"), dict) else {}
    account = filters.get("account")
    evidence = context.get("position_sizing_evidence")
    scope = evidence.get("scope") if isinstance(evidence, dict) else None
    sizing_accounts = scope.get("accounts") if isinstance(scope, dict) else None
    sizing_accounts = sizing_accounts if isinstance(sizing_accounts, list) else []
    if len(sizing_accounts) == 1:
        if account is not None and account != sizing_accounts[0]:
            raise ValueError("portfolio account scope conflicts")
        account = sizing_accounts[0]
    market = (symbol_market(symbol) or "").lower() or None
    if resolved_strategy is None:
        return resolve_strategy(mode=mode, config=cfg, account=account, market=market)
    validate_strategy_identity(
        {"strategy_core": resolved_strategy.identity}, mode=mode, account=account, market=market,
    )
    return resolved_strategy


def same_symbol_ranking_context(*, symbol: str, strategy: ResolvedStrategy, portfolio_ctx: dict | None) -> dict:
    """Adapt frozen ledger facts only; pricing and ranking belong to domain owners."""
    portfolio = portfolio_ctx or {}
    option = portfolio.get("option_ctx") or {}
    filters = option.get("filters") or {}
    result = {
        "status": "unavailable", "reason": "opening_price_context_unavailable", "prices": [],
        "account": strategy.account, "market": strategy.market, "symbol": symbol, "mode": strategy.mode,
        "currency": "USD" if strategy.market == "us" else "HKD" if strategy.market == "hk" else None,
        "broker": filters.get("broker"), "as_of": option.get("as_of_utc"),
        "decision_state_fingerprint": option.get("decision_state_fingerprint"),
    }
    if strategy.account is None:
        return {**result, "status": "not_applicable", "reason": "account_not_provided"}
    if filters.get("account") != strategy.account:
        return {**result, "reason": "opening_price_account_mismatch"}
    source = option.get("ordinary_opening_prices")
    if (option.get("context_status") != "available" or option.get("decision_snapshot_status") != "trusted"
            or not result["decision_state_fingerprint"] or not isinstance(source, dict)
            or source.get("status") != "available"):
        return result
    groups = source.get("by_symbol")
    if not isinstance(groups, dict):
        return result
    symbol_groups = groups.get(symbol, {})
    if not isinstance(symbol_groups, dict):
        return result
    group = symbol_groups.get(strategy.mode)
    if group is None:
        return {**result, "status": "available", "reason": None}
    if not isinstance(group, dict):
        return result
    if group.get("currency") != result["currency"]:
        return {**result, "reason": "opening_price_currency_mismatch"}
    return {**result, **group}


def attach_strategy_identity(row: dict[str, Any], strategy: ResolvedStrategy) -> dict[str, Any]:
    previous = validate_strategy_identity(row, mode=strategy.mode, resolved=strategy)
    if previous is not None and previous != strategy:
        raise ValueError("candidate identity conflicts with resolved strategy")
    out = {**row, "strategy_core": {**strategy.identity, "runtime": runtime_identity()}}
    validate_strategy_identity(
        out, mode=strategy.mode, resolved=strategy, market=(symbol_market(row.get("symbol")) or "").lower() or None,
    )
    return out


@dataclass(frozen=True)
class CandidateScanConfig:
    """Application inputs for building a calculable opening-candidate universe.

    Strategy thresholds remain in this compatibility-shaped object because the
    human scan CLI still accepts them.  The scanner deliberately does not apply
    them: the sole formal gate and ranking live in Candidate Engine and are
    invoked after earnings, currency and account-capacity facts are attached.
    """

    mode: str
    symbols: list[str]
    input_root: Path
    min_dte: int
    max_dte: int
    min_strike: float | None
    max_strike: float | None
    min_open_interest: float | None
    min_volume: float | None
    max_spread_ratio: float | None
    min_annualized_net_return: float | None
    min_net_income: float
    reject_stage: str = "candidate_calculation"
    strategy_family: str | None = None
    strategy_profile: str | None = None
    required_data_frames: Mapping[str, pd.DataFrame] | None = None
    resolved_strategy: ResolvedStrategy | None = None
    decision_now_utc: str | None = None


@dataclass(frozen=True)
class CandidateScanDependencies:
    compute_metrics_fn: Callable[[CandidateContractInput], dict[str, Any] | None]
    build_row_fn: Callable[
        [CandidateContractInput, CandidateBaseValues, dict[str, Any]],
        dict[str, Any] | None,
    ]
    metric_reject_reason_fn: Callable[[CandidateContractInput], dict[str, Any] | None] | None = None


def _load_required_data_rows(
    *,
    input_root: Path,
    symbol: str,
    mode: str,
    frames: Mapping[str, pd.DataFrame] | None = None,
) -> pd.DataFrame:
    supplied = frames.get(symbol) if frames is not None else None
    if frames is not None and supplied is None:
        from src.application.required_data_snapshot import FrozenRequiredDataUnavailable

        raise FrozenRequiredDataUnavailable(symbol=symbol, reason="symbol_entry_missing")
    if supplied is not None:
        df = supplied
    else:
        path = Path(input_root) / "parsed" / f"{symbol}_required_data.csv"
        try:
            df = pd.read_csv(path, float_precision="round_trip", converters={field: str for field in ("multiplier", "chain_multiplier", "snapshot_multiplier")})
        except (FileNotFoundError, pd.errors.EmptyDataError):
            return pd.DataFrame()
    if df.empty or "option_type" not in df.columns:
        return pd.DataFrame()
    return cast(pd.DataFrame, df.loc[df["option_type"] == mode].copy())


def _base_values(
    contract: CandidateContractInput,
    metrics: dict[str, Any],
) -> CandidateBaseValues | None:
    if contract.dte is None or contract.strike is None:
        return None
    return CandidateBaseValues(
        dte=int(contract.dte),
        strike=float(contract.strike),
        open_interest=contract.open_interest,
        volume=contract.volume,
        spread=_optional_float(metrics.get("spread")),
        spread_ratio=_optional_float(metrics.get("spread_ratio")),
    )


def _optional_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed else None


def calculation_rejection(normalized_input: Mapping[str, Any], reason: Mapping[str, Any] | None) -> dict[str, Any]:
    """The scan adapter owns calculation-failure precedence and projection."""
    detail = dict(reason or {})
    specific_reason = str(
        detail.get("rule") or "candidate_metrics_unavailable"
    )
    opening_status = str(
        normalized_input.get("opening_contract_status") or ""
    ).strip().lower()
    opening_reason_codes = normalized_input.get("opening_contract_reason_codes")
    no_bid_evidence = (
        opening_status == "ineligible"
        and isinstance(opening_reason_codes, (list, tuple))
        and "option_no_current_bid" in opening_reason_codes
    )
    # Precedence list: the first rule whose condition matches wins, and the
    # fallback is the general input-invalid reason.
    reject_reason = REJECT_INPUT_INVALID
    for matched, candidate_reason in (
        (specific_reason == REJECT_EVIDENCE_UNAVAILABLE and no_bid_evidence, REJECT_EVIDENCE_UNAVAILABLE),
        (opening_status == "ineligible", REJECT_CONTRACT_INELIGIBLE),
        (opening_status in {"data_unavailable", "market_closed"}, REJECT_EVIDENCE_UNAVAILABLE),
        (specific_reason == REJECT_EVIDENCE_UNAVAILABLE, REJECT_EVIDENCE_UNAVAILABLE),
        (specific_reason == REJECT_CONTRACT_INELIGIBLE, REJECT_CONTRACT_INELIGIBLE),
        (specific_reason in _DEFINITIVE_CONTRACT_EVIDENCE_REASONS, REJECT_CONTRACT_INELIGIBLE),
        (opening_status != "ready", REJECT_INPUT_INVALID),
        (specific_reason in _DEFINITIVE_CALCULATION_REASONS, REJECT_POLICY_REJECTED),
    ):
        if matched:
            reject_reason = candidate_reason
            break
    return {
        "stage": STAGE_INPUT_NORMALIZATION,
        "reason": reject_reason,
        "message": str(
            detail.get("message") or "candidate metrics unavailable"
        ),
        "metric_value": {
            "reason_code": specific_reason,
            "metric_value": detail.get("metric_value"),
        },
        "threshold": detail.get("threshold"),
    }


def _calculation_decision_record(
    *,
    contract: CandidateContractInput,
    config: CandidateScanConfig,
    reason: dict[str, Any] | None,
) -> dict[str, Any]:
    normalized_input = contract.to_gate_payload()
    if config.decision_now_utc is not None:
        normalized_input["decision_now_utc"] = config.decision_now_utc
    if config.resolved_strategy is not None:
        normalized_input = attach_strategy_identity(normalized_input, config.resolved_strategy)
    opening_decision = build_candidate_decision(
        mode=config.mode,
        symbol=contract.symbol,
        contract_symbol=contract.contract_symbol,
        accepted=False,
        rejects=[calculation_rejection(normalized_input, reason)],
        normalized_input=normalized_input,
    )
    return {
        "normalized_input": normalized_input,
        "opening_decision": opening_decision,
    }


def run_candidate_scan(
    *,
    config: CandidateScanConfig,
    deps: CandidateScanDependencies,
    calculation_decision_sink_fn: (
        Callable[[list[dict[str, Any]]], None] | None
    ) = None,
) -> pd.DataFrame:
    """Build normalized, calculable rows; do not filter or rank strategy policy."""

    if config.resolved_strategy is not None and config.resolved_strategy.mode != config.mode:
        raise ValueError("resolved strategy mode conflicts with scan")
    if config.decision_now_utc is not None:
        decision_time_from_input({"decision_now_utc": config.decision_now_utc})
    rows: list[dict[str, Any]] = []
    calculation_decisions: list[dict[str, Any]] = []
    for symbol in config.symbols:
        data = _load_required_data_rows(
            input_root=config.input_root,
            symbol=symbol,
            mode=config.mode,
            frames=config.required_data_frames,
        )
        for raw_row in futu_dataframe_records(data):
            contract = CandidateContractInput.from_row(raw_row, mode=config.mode)
            metrics = deps.compute_metrics_fn(contract)
            base_values = _base_values(contract, metrics or {})
            if not metrics or base_values is None:
                detail: dict[str, Any] | None = None
                if deps.metric_reject_reason_fn is not None:
                    try:
                        detail = deps.metric_reject_reason_fn(contract)
                    except Exception:
                        detail = None
                decision = _calculation_decision_record(contract=contract, config=config, reason=detail)
                decision["normalized_input"].update(required_data_candidate_coverage(
                    raw_row, data.attrs.get("required_data_coverage"),
                ))
                calculation_decisions.append(decision)
                continue
            candidate = deps.build_row_fn(contract, base_values, metrics)
            if candidate is not None:
                candidate.update(required_data_candidate_coverage(
                    raw_row, data.attrs.get("required_data_coverage"),
                ))
                if config.decision_now_utc is not None:
                    candidate["decision_now_utc"] = config.decision_now_utc
                if config.resolved_strategy is not None:
                    candidate = attach_strategy_identity(candidate, config.resolved_strategy)
                rows.append(candidate)

    out = pd.DataFrame(rows)
    if not out.empty:
        out = annotate_candidates_with_earnings_evidence(
            out,
            input_root=config.input_root,
        )

    if calculation_decision_sink_fn is not None:
        calculation_decision_sink_fn(calculation_decisions)
    return out


def candidate_diagnostics_from_decisions(decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Retain rejection details without reclassifying the owning decision.

    Counts are per reason and expiration, not additive across reasons. Identity
    sets prevent the same contract from being counted twice for one reason.
    """
    grouped: dict[tuple[str, str, str], set[str]] = {}
    for index, record in enumerate(decisions):
        decision = record.get("opening_decision", record)
        if decision.get("accepted"):
            continue
        normalized = decision.get("normalized_input") or record.get("normalized_input") or {}
        expiration = str(normalized.get("expiration") or "")
        identity = str(decision.get("contract_symbol") or normalized.get("contract_symbol") or index)
        for reject in decision.get("rejects") or []:
            reason = reject.get("reason")
            if reason not in _EVIDENCE_UNAVAILABLE_REASONS and reason != REJECT_CONTRACT_INELIGIBLE:
                continue
            outcome = "ineligible" if reason == REJECT_CONTRACT_INELIGIBLE else "unavailable"
            detail = reject.get("metric_value")
            codes = []
            # Calculation rejects wrap the original calculation payload once;
            # policy rejects already carry the direct metric value.
            for value in (detail, detail.get("metric_value") if isinstance(detail, dict) else None):
                if isinstance(value, dict):
                    if isinstance(value.get("reason_codes"), (list, tuple)) and value["reason_codes"]:
                        codes = list(value["reason_codes"])
                    elif value.get("reason_code"):
                        codes = [value["reason_code"]]
            for code in codes or [reason]:
                grouped.setdefault((outcome, str(code), expiration), set()).add(identity)
    return [{"outcome": outcome, "reason_code": reason, "expiration": expiration,
             "contract_count": len(identities)}
            for (outcome, reason, expiration), identities in sorted(grouped.items())]


def evidence_summary_from_decisions(
    *,
    decisions: list[dict[str, Any]],
    accepted_count: int,
) -> dict[str, Any]:
    """Aggregate per-contract opening evidence into scope-level counters.

    Counters let the orchestration layer distinguish a genuine no-candidate
    outcome from evidence that could not even be evaluated, instead of
    projecting both as a normal zero-candidate scan.

    Accepts the raw decision payloads captured by the decision sink (each has
    an ``opening_decision`` mapping), so callers can compute the summary even
    after pandas operations drop DataFrame attrs.
    """

    ineligible = 0
    evidence_unavailable = 0
    diagnostic_gap_count = 0
    policy_rejected = 0
    unavailable_by_reason: dict[str, int] = {}
    diagnostic_gaps_by_reason: dict[str, int] = {}
    accepted_decisions = 0
    unavailable_reasons = _EVIDENCE_UNAVAILABLE_REASONS
    for record in decisions:
        if not isinstance(record, dict):
            raise ValueError("candidate evidence decision must be an object")
        decision = (
            record.get("opening_decision")
            if isinstance(record.get("opening_decision"), dict)
            else record
        )
        if not isinstance(decision, dict):
            raise ValueError("candidate opening decision must be an object")
        rejects = (decision or {}).get("rejects") or []
        reasons = [
            str(item.get("reason") or "")
            for item in rejects
            if isinstance(item, dict)
        ]
        if bool((decision or {}).get("accepted")):
            accepted_decisions += 1
            continue
        matched_unavailable_reasons = unavailable_reasons.intersection(reasons)
        definitive_reasons = set(reasons) - unavailable_reasons
        gap_codes: list[str] = []
        if matched_unavailable_reasons:
            diagnostic_gap_count += 1
            for item in rejects:
                if (
                    not isinstance(item, dict)
                    or str(item.get("reason") or "")
                    not in matched_unavailable_reasons
                ):
                    continue
                value = item.get("metric_value")
                code = None
                if isinstance(value, dict):
                    raw_codes = value.get("reason_codes")
                    if isinstance(raw_codes, (list, tuple)) and raw_codes:
                        code = str(raw_codes[0])
                    elif value.get("reason_code"):
                        code = str(value.get("reason_code"))
                gap_codes.append(code or "evidence_unavailable")
            for code in sorted(set(gap_codes)):
                diagnostic_gaps_by_reason[code] = (
                    diagnostic_gaps_by_reason.get(code, 0) + 1
                )
        if matched_unavailable_reasons and not definitive_reasons:
            evidence_unavailable += 1
            for code in sorted(set(gap_codes or ["evidence_unavailable"])):
                unavailable_by_reason[code] = unavailable_by_reason.get(code, 0) + 1
        elif REJECT_CONTRACT_INELIGIBLE in reasons:
            ineligible += 1
        else:
            policy_rejected += 1
    if accepted_decisions != accepted_count:
        raise ValueError("accepted candidate count does not match decision evidence")
    evaluated = len(decisions)
    return {
        "evaluated_contract_count": evaluated,
        "accepted_count": accepted_count,
        "contract_ineligible_count": ineligible,
        "policy_rejected_count": policy_rejected,
        "evidence_unavailable_count": evidence_unavailable,
        "eligibility_unresolved_count": evidence_unavailable,
        "diagnostic_evidence_gap_count": diagnostic_gap_count,
        "unavailable_by_reason": unavailable_by_reason,
        "diagnostic_gaps_by_reason": diagnostic_gaps_by_reason,
    }


def project_evidence_scan_status(
    *,
    evidence: dict[str, Any],
    candidate_count: int,
) -> tuple[str, str | None]:
    """Project unresolved eligibility evidence into the shared scan status."""

    unresolved = int(
        evidence.get(
            "eligibility_unresolved_count",
            evidence.get("evidence_unavailable_count") or 0,
        )
        or 0
    )
    if candidate_count > 0:
        return "completed", "partial_data" if unresolved > 0 else None
    if unresolved == 0:
        return "completed", "no_candidate"
    evaluated = int(evidence.get("evaluated_contract_count") or 0)
    if evaluated > 0 and unresolved < evaluated:
        return "completed", "partial_data"
    return "unavailable", "data_unavailable"
