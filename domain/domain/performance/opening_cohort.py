"""OM v5 opening-cohort performance reducer (dual time window, zero look-ahead)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from domain.domain.ledger.cash_facts import cash_facts_for_trade_event
from domain.domain.ledger.economics import OptionEconomicAllocation, fee_fact_for_event
from domain.domain.ledger.events import CLOSE_EVENT_TYPES, LedgerDiagnostic, TradeEvent, lot_id_for_open_event
from domain.domain.ledger.fees import FeeBasis, FeeFact
from domain.domain.ledger.lots import PositionLot
from domain.domain.ledger.projection import ProjectionResult
from domain.domain.money import quantize_money, to_decimal
from domain.domain.option_position_identity import normalize_broker
from domain.domain.performance.attribution import valid_combo_group_ids
from domain.domain.performance.cash_conversion import (
    FOREIGN_METHODS,
    cash_conversion_timestamp_ms,
    validate_observed_cash_conversion,
)
from domain.domain.performance.models import CAPITAL_DAYS_QUANTUM, MILLISECONDS_PER_DAY
from domain.domain.performance.period import OpeningCohortWindow
from domain.domain.performance.weighted_reducer import (
    PERFORMANCE_PARTIAL_PROJECTION_CODES,
    PerformanceScopeError,
)
from domain.domain.strategy_membership import (
    OptionStrategyMembership,
    resolve_option_strategy_membership,
)
from domain.domain.trade_contract_identity import canonical_contract_symbol

_REPORTING_TIMEZONE = ZoneInfo("Asia/Shanghai")
_RATE_QUANTUM = Decimal("0.000000000001")
_DAYS_QUANTUM = Decimal("0.000000000001")
_ECONOMIC_FAILURES = frozenset({
    "currency_conflict",
    "economic_adjust_invalid",
    "economic_adjust_non_conserving",
})
_DIAGNOSTIC_REASONS = {
    "economic_adjust_invalid": "economic_adjust_invalid",
    "economic_adjust_non_conserving": "economic_adjust_non_conserving",
    "combo_membership_incomplete": "strategy_attribution_conflict",
    "csp_lc_membership_incomplete": "strategy_attribution_conflict",
    "cc_lp_membership_incomplete": "strategy_attribution_conflict",
    "target_economic_units_mismatch": "currency_conflict",
}
_EXPIRY_CLOSE_TYPES = frozenset({
    "expiry",
    "expire_auto_close",
    "expire_close",
    "expire_worthless",
    "expiration_close",
    "expiration_zero_close",
    "expired",
    "worthless_expiry",
})
_ZERO_PRINCIPAL_CLOSE_TYPES = frozenset({
    "assignment",
    "exercise",
    *_EXPIRY_CLOSE_TYPES,
})
COHORT_LEG_TYPES = ("sell_put", "sell_call", "buy_put", "buy_call")
COHORT_STRATEGIES = ("csp", "cc", "csp_lc", "cc_lp", "wheel", "unassigned")
COHORT_GROUP_BY_DIMENSIONS = (
    "account",
    "broker",
    "symbol",
    "currency",
    "leg_type",
    "strategy",
    "opening_month",
    "opening_year",
)
_RESEARCH_FIELDS = (
    "recommendation_id",
    "policy_version",
    "policy_hash",
    "opening_dte",
    "opening_delta",
    "opening_iv",
    "opening_rv",
    "opening_iv_minus_rv",
    "opening_spread_ratio",
    "attribution_status",
)
_SELL_QUALITY_DISCLAIMER = "以上为期权现金盈亏质量，不含指派后正股持有损益（接股后正股损益归入综合绩效 evaluation）"
_BUY_QUALITY_DISCLAIMER = "以上为期权现金盈亏质量，主动行权后的股票损益归入综合绩效 evaluation"


class CohortQualityStatus(str, Enum):
    OBSERVED = "observed"
    ESTIMATED = "estimated"
    INCOMPLETE = "incomplete"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class CohortShareFact:
    fact_id: str
    open_lot_id: str
    open_event_id: str
    terminal_event_id: str | None
    account: str
    broker: str
    symbol: str
    currency: str
    membership: OptionStrategyMembership
    opened_at_ms: int
    terminal_at_ms: int | None
    expiration_ymd: str
    terminal_kind: str | None
    state: str  # "open" | "terminated" | "unresolved_after_expiry" | "failed"
    strike: Decimal
    multiplier: Decimal
    contracts: int
    opening_gross_cash: Decimal
    opening_fee_cash: Decimal | None  # signed (<= 0 for charges)
    opening_net_cash: Decimal | None
    subsequent_gross_cash: Decimal | None  # 0 for open/expiry/assignment/exercise
    subsequent_fee_cash: Decimal | None  # signed (<= 0 for charges); 0 for open
    subsequent_net_cash: Decimal | None
    cumulative_net_cash: Decimal | None
    occupied_capital: Decimal | None
    holding_days: Decimal | None  # terminated holding days (>=1) or open elapsed days
    capital_days: Decimal | None
    effective_end_at_ms: int | None  # closed_at_ms for terminated, obs_end for open
    opening_gross_missing: tuple[str, ...] = ()
    opening_fee_missing: tuple[str, ...] = ()
    subsequent_gross_missing: tuple[str, ...] = ()
    subsequent_fee_missing: tuple[str, ...] = ()
    capital_missing: tuple[str, ...] = ()
    lifecycle_missing: tuple[str, ...] = ()
    lot_missing: tuple[str, ...] = ()
    status: CohortQualityStatus = CohortQualityStatus.OBSERVED
    missing: tuple[str, ...] = ()
    research: Mapping[str, Any] = field(default_factory=dict)

    @property
    def leg_type(self) -> str:
        return self.membership.leg_type

    @property
    def strategy(self) -> str:
        return self.membership.strategy

    @property
    def strategy_group_id(self) -> str | None:
        return self.membership.strategy_group_id

    @property
    def source_lot_id(self) -> str | None:
        return self.membership.source_lot_id


@dataclass(frozen=True)
class OpeningCohortReduction:
    window: OpeningCohortWindow
    facts: tuple[CohortShareFact, ...]
    lifecycle: Mapping[str, Any]
    cohort_cashflow: Mapping[str, Any]
    cohort_income: Mapping[str, Any]
    trade_quality: Mapping[str, Any]
    capital_efficiency: Mapping[str, Any]
    groups: tuple[Mapping[str, Any], ...]
    quality_status: CohortQualityStatus
    quality_missing: tuple[str, ...]
    diagnostics: tuple[LedgerDiagnostic, ...]


def reduce_opening_cohort_performance(
    projection: ProjectionResult,
    *,
    window: OpeningCohortWindow,
    account: str | None = None,
    accounts: Iterable[str] | None = None,
    broker: str | None = None,
    symbol: str | None = None,
    leg_type: str | None = None,
    strategy: str | None = None,
    group_by: Sequence[str] | None = None,
) -> OpeningCohortReduction:
    """Reduce a cutoff-projected ledger snapshot into v5 opening-cohort metrics."""
    account_scopes, broker_scope, symbol_scope, leg_type_scope, strategy_scope, group_dims = (
        _normalize_cohort_filters(
            account=account,
            accounts=accounts,
            broker=broker,
            symbol=symbol,
            leg_type=leg_type,
            strategy=strategy,
            group_by=group_by,
        )
    )
    allocations_by_lot: dict[str, list[OptionEconomicAllocation]] = defaultdict(list)
    for allocation in projection.allocations:
        allocations_by_lot[allocation.target_lot_id].append(allocation)
    lots_by_id = {lot.lot_id: lot for lot in projection.lots}
    events_by_id = {event.event_id: event for event in projection.effective_cash_events}
    opens_by_lot = {lot_id_for_open_event(event): event for event in projection.effective_open_events}

    pre_failed_lot_ids = _pre_failed_lot_ids(projection.diagnostics)
    valid_groups = valid_combo_group_ids(projection.effective_open_events)

    selected_lot_ids: set[str] = set()
    memberships_by_lot: dict[str, OptionStrategyMembership] = {}
    for lot_id, lot in lots_by_id.items():
        if lot.asset_type != "option":
            continue
        if account_scopes and lot.contract_key.account not in account_scopes:
            continue
        if broker_scope and lot.contract_key.broker != broker_scope:
            continue
        if not window.contains_opening(lot.opened_at_ms):
            continue
        if symbol_scope and lot.contract_key.underlying_symbol != symbol_scope:
            continue
        open_event = opens_by_lot.get(lot_id)
        if open_event is not None:
            membership = resolve_option_strategy_membership(
                lot.contract_key,
                lot.position_side,
                open_event.raw_payload,
                valid_combo_group_ids=valid_groups,
                source_id=open_event.event_id,
            )
        elif lot_id in pre_failed_lot_ids:
            membership = resolve_option_strategy_membership(lot.contract_key, lot.position_side, None)
        else:
            raise PerformanceScopeError("effective opening facts are incomplete")
        if leg_type_scope and membership.leg_type != leg_type_scope:
            continue
        if strategy_scope and membership.strategy != strategy_scope:
            continue
        selected_lot_ids.add(lot_id)
        memberships_by_lot[lot_id] = membership

    diagnostics, unattributable_missing, affected_lot_missing, failed_lot_ids = _collect_cohort_diagnostics(
        projection.diagnostics,
        lots_by_id=lots_by_id,
        selected_lot_ids=selected_lot_ids,
        window=window,
        accounts=account_scopes,
        broker=broker_scope,
    )

    if set(allocations_by_lot) - set(lots_by_id):
        raise PerformanceScopeError("economic allocation targets an unknown lot")

    facts = _build_cohort_facts(
        selected_lot_ids,
        lots_by_id=lots_by_id,
        opens_by_lot=opens_by_lot,
        events_by_id=events_by_id,
        allocations_by_lot=allocations_by_lot,
        memberships_by_lot=memberships_by_lot,
        affected_lot_missing=affected_lot_missing,
        failed_lot_ids=failed_lot_ids,
        window=window,
    )

    cny_ctx = _build_cny_context(
        facts,
        all_allocations=projection.allocations,
        events_by_id=events_by_id,
        lots_by_id=lots_by_id,
        opens_by_lot=opens_by_lot,
        observation_end_exclusive_ms=window.observation_end_exclusive_ms,
    )
    scoped_missing = tuple(
        reason for reason in unattributable_missing if reason != "strategy_attribution_conflict"
    )
    root = _aggregate_cohort_bundle(
        facts,
        cny_ctx=cny_ctx,
        scoped_missing=scoped_missing,
    )
    groups = _build_groups(
        facts,
        group_dims=group_dims,
        cny_ctx=cny_ctx,
        scoped_missing=scoped_missing,
    )
    group_missing = {
        reason
        for group in groups
        if group["quality"]["status"] == CohortQualityStatus.INCOMPLETE
        for reason in group["quality"]["missing"]
    }
    all_missing = tuple(sorted({*root["quality_missing"], *group_missing}))
    root_status = (
        CohortQualityStatus.INCOMPLETE
        if all_missing or root["quality_status"] == CohortQualityStatus.INCOMPLETE
        else root["quality_status"]
    )
    return OpeningCohortReduction(
        window=window,
        facts=facts,
        lifecycle=root["lifecycle"],
        cohort_cashflow=root["cohort_cashflow"],
        cohort_income=root["cohort_income"],
        trade_quality=root["trade_quality"],
        capital_efficiency=root["capital_efficiency"],
        groups=groups,
        quality_status=root_status,
        quality_missing=all_missing,
        diagnostics=diagnostics,
    )


def _normalize_cohort_filters(
    *,
    account: str | None,
    accounts: Iterable[str] | None,
    broker: str | None,
    symbol: str | None,
    leg_type: str | None,
    strategy: str | None,
    group_by: Sequence[str] | None,
) -> tuple[set[str], str | None, str | None, str | None, str | None, tuple[str, ...]]:
    account_scope = str(account or "").strip().lower()
    normalized_accounts: set[str] = set()
    if accounts is not None:
        if isinstance(accounts, (str, bytes)):
            raise ValueError("accounts must contain nonblank account names")
        for item in accounts:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("accounts must contain nonblank account names")
            normalized_accounts.add(item.strip().lower())
        if not normalized_accounts:
            raise ValueError("accounts must contain nonblank account names")
    account_scopes = {account_scope} if account_scope else normalized_accounts

    if broker is not None and (not isinstance(broker, str) or not broker.strip()):
        raise ValueError("broker must be nonblank")
    broker_scope = normalize_broker(broker) if broker is not None else None

    symbol_scope: str | None = None
    if symbol is not None:
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("symbol must be nonblank")
        canonical = canonical_contract_symbol(symbol)
        if not canonical:
            raise ValueError("symbol is invalid")
        symbol_scope = canonical

    leg_type_scope: str | None = None
    if leg_type is not None:
        if not isinstance(leg_type, str) or leg_type.strip().lower() not in COHORT_LEG_TYPES:
            raise ValueError(f"leg_type must be one of: {', '.join(COHORT_LEG_TYPES)}")
        leg_type_scope = leg_type.strip().lower()

    strategy_scope: str | None = None
    if strategy is not None:
        if not isinstance(strategy, str) or strategy.strip().lower() not in COHORT_STRATEGIES:
            raise ValueError(f"strategy must be one of: {', '.join(COHORT_STRATEGIES)}")
        strategy_scope = strategy.strip().lower()

    dims: list[str] = []
    if group_by is not None:
        if isinstance(group_by, (str, bytes)):
            raise ValueError("group_by must be an array of dimension names")
        seen: set[str] = set()
        for raw_dim in group_by:
            if not isinstance(raw_dim, str) or not raw_dim.strip():
                raise ValueError("group_by dimensions must be nonblank strings")
            dim = raw_dim.strip().lower()
            if dim not in COHORT_GROUP_BY_DIMENSIONS:
                raise ValueError(
                    f"group_by dimension must be one of: {', '.join(COHORT_GROUP_BY_DIMENSIONS)}"
                )
            if dim in seen:
                raise ValueError(f"duplicate group_by dimension: {dim}")
            seen.add(dim)
            dims.append(dim)

    return account_scopes, broker_scope, symbol_scope, leg_type_scope, strategy_scope, tuple(dims)


def _diagnostic_target_lot_ids(diagnostic: LedgerDiagnostic) -> tuple[str, ...]:
    details = diagnostic.details if isinstance(diagnostic.details, dict) else {}
    raw_ids: list[Any] = [details.get("target_lot_id"), details.get("lot_id")]
    raw_many = details.get("target_lot_ids")
    if isinstance(raw_many, (list, tuple)):
        raw_ids.extend(raw_many)
    seen: list[str] = []
    for item in raw_ids:
        lot_id = str(item or "").strip()
        if lot_id and lot_id not in seen:
            seen.append(lot_id)
    return tuple(seen)


def _pre_failed_lot_ids(raw_diagnostics: Sequence[LedgerDiagnostic]) -> set[str]:
    failed: set[str] = set()
    for item in raw_diagnostics:
        reason = _DIAGNOSTIC_REASONS.get(item.code)
        if reason not in _ECONOMIC_FAILURES:
            continue
        failed.update(_diagnostic_target_lot_ids(item))
    return failed


def _collect_cohort_diagnostics(
    raw_diagnostics: Sequence[LedgerDiagnostic],
    *,
    lots_by_id: Mapping[str, PositionLot],
    selected_lot_ids: set[str],
    window: OpeningCohortWindow,
    accounts: set[str],
    broker: str | None,
) -> tuple[
    tuple[LedgerDiagnostic, ...],
    tuple[str, ...],
    dict[str, tuple[str, ...]],
    set[str],
]:
    diagnostics: list[LedgerDiagnostic] = []
    unattributable_reasons: set[str] = set()
    affected: dict[str, set[str]] = defaultdict(set)
    for item in raw_diagnostics:
        if accounts and item.account and item.account not in accounts:
            continue
        if broker and item.broker and normalize_broker(item.broker) != broker:
            continue
        details = item.details if isinstance(item.details, dict) else {}
        target_lot_ids = _diagnostic_target_lot_ids(item)
        attributable = (
            bool(target_lot_ids)
            and details.get("cohort_time_unreliable") is not True
            and all(lot_id in lots_by_id for lot_id in target_lot_ids)
        )
        if attributable:
            matched_selected = [lot_id for lot_id in target_lot_ids if lot_id in selected_lot_ids]
            if not matched_selected:
                continue
            if item.severity == "error" and item.code not in PERFORMANCE_PARTIAL_PROJECTION_CODES:
                raise PerformanceScopeError("ledger projection contains an in-scope error")
            diagnostics.append(item)
            reason = _DIAGNOSTIC_REASONS.get(item.code)
            if reason:
                for lot_id in matched_selected:
                    affected[lot_id].add(reason)
        else:
            if not _diagnostic_in_opening_window(item, lots_by_id=lots_by_id, window=window):
                continue
            if item.severity == "error" and item.code not in PERFORMANCE_PARTIAL_PROJECTION_CODES:
                raise PerformanceScopeError("ledger projection contains an in-scope error")
            diagnostics.append(item)
            reason = _DIAGNOSTIC_REASONS.get(item.code)
            if reason:
                unattributable_reasons.add(reason)
                for lot_id in target_lot_ids:
                    if lot_id in selected_lot_ids:
                        affected[lot_id].add(reason)
    scoped = tuple(diagnostics)
    affected_lot_missing = {key: tuple(sorted(val)) for key, val in affected.items()}
    failed_lot_ids = {
        lot_id
        for lot_id, missing in affected_lot_missing.items()
        if _ECONOMIC_FAILURES.intersection(missing)
    }
    return scoped, tuple(sorted(unattributable_reasons)), affected_lot_missing, failed_lot_ids


def _diagnostic_in_opening_window(
    diagnostic: LedgerDiagnostic,
    *,
    lots_by_id: Mapping[str, PositionLot],
    window: OpeningCohortWindow,
) -> bool:
    details = diagnostic.details if isinstance(diagnostic.details, dict) else {}
    if details.get("cohort_time_unreliable") is True:
        return True
    lot_ids = _diagnostic_target_lot_ids(diagnostic)
    if not lot_ids or any(item not in lots_by_id for item in lot_ids):
        return True
    return any(window.contains_opening(lots_by_id[item].opened_at_ms) for item in lot_ids)


def _build_cohort_facts(
    selected_lot_ids: set[str],
    *,
    lots_by_id: Mapping[str, PositionLot],
    opens_by_lot: Mapping[str, TradeEvent],
    events_by_id: Mapping[str, TradeEvent],
    allocations_by_lot: Mapping[str, Sequence[OptionEconomicAllocation]],
    memberships_by_lot: Mapping[str, OptionStrategyMembership],
    affected_lot_missing: Mapping[str, tuple[str, ...]],
    failed_lot_ids: set[str],
    window: OpeningCohortWindow,
) -> tuple[CohortShareFact, ...]:
    facts: list[CohortShareFact] = []
    for lot_id in sorted(selected_lot_ids):
        lot = lots_by_id[lot_id]
        membership = memberships_by_lot[lot_id]
        lot_missing = set(affected_lot_missing.get(lot_id, ()))
        if lot_id in failed_lot_ids:
            facts.append(_failed_cohort_fact(lot, membership=membership, missing=tuple(sorted(lot_missing))))
            continue
        open_event = opens_by_lot[lot_id]
        lot_missing.update(membership.issues)
        research = _extract_research_fields(lot, open_event)
        admitted = sorted(
            (
                item
                for item in allocations_by_lot.get(lot_id, ())
                if item.closed_at_ms < window.observation_end_exclusive_ms
            ),
            key=lambda item: (item.closed_at_ms, item.allocation_id),
        )
        allocated_contracts = sum(item.contracts for item in admitted)
        remaining = lot.contracts_opened - allocated_contracts
        if remaining < 0:
            raise PerformanceScopeError("allocation contracts exceed the opening lot")
        # Conserve quantized lot opening gross across all partial-close slices + residual
        # using cumulative 6-place ROUND_HALF_UP differencing (same conservation rule as CNY).
        total_open_gross = _opening_gross(lot, lot.contracts_opened)
        cum_contracts = 0
        prev_open_gross = Decimal(0)
        for allocation in admitted:
            cum_contracts += allocation.contracts
            cum_open_gross = (
                quantize_money(
                    total_open_gross * Decimal(cum_contracts) / Decimal(lot.contracts_opened)
                )
                if lot.contracts_opened > 0
                else Decimal(0)
            )
            slice_open_gross = quantize_money(cum_open_gross - prev_open_gross)
            prev_open_gross = cum_open_gross
            facts.append(
                _terminated_cohort_fact(
                    lot,
                    allocation,
                    close_event=events_by_id.get(allocation.close_event_id),
                    membership=membership,
                    lot_missing=tuple(sorted(lot_missing)),
                    window=window,
                    research=research,
                    opening_gross_override=slice_open_gross,
                )
            )
        if remaining > 0:
            residual_open_gross = quantize_money(total_open_gross - prev_open_gross)
            facts.append(
                _residual_cohort_fact(
                    lot,
                    open_event,
                    admitted,
                    remaining=remaining,
                    membership=membership,
                    lot_missing=tuple(sorted(lot_missing)),
                    window=window,
                    research=research,
                    opening_gross_override=residual_open_gross,
                )
            )
    return tuple(sorted(facts, key=_cohort_fact_sort_key))


def _opening_gross(lot: PositionLot, contracts: int) -> Decimal:
    amount = quantize_money(
        to_decimal(lot.premium_open, field_name="premium")
        * to_decimal(lot.multiplier, field_name="multiplier")
        * Decimal(contracts)
    )
    return amount if lot.position_side == "short" else -amount


def _fee_missing(fee: FeeFact, *, exercise: bool = False) -> tuple[str, ...]:
    if fee.basis == FeeBasis.ACTUAL:
        return ()
    if fee.basis == FeeBasis.ESTIMATED:
        return ("fee_estimated",)
    return ("exercise_fee_missing",) if exercise else ("fee_missing",)


def _signed_actual_fee(fee: FeeFact) -> Decimal | None:
    if fee.basis != FeeBasis.ACTUAL or fee.amount is None:
        return None
    return quantize_money(-fee.amount)


def _terminal_kind(
    allocation: OptionEconomicAllocation,
    close_event: TradeEvent | None = None,
) -> str:
    """Cross-validate position side, close event_type, and payload close_type aliases.

    Returns ``"conflicting"`` whenever side, event_type, and close_type disagree
    (e.g., short leg closed as sell_to_close/exercise, long leg closed as
    buy_to_close/assignment, or assignment event carrying close_type=expire_close).
    """
    side = str(allocation.position_side or "").strip().lower()
    event_type = (
        str(close_event.event_type or "").strip().lower()
        if close_event is not None
        else ""
    )
    payload = (
        close_event.raw_payload
        if close_event is not None and isinstance(close_event.raw_payload, Mapping)
        else {}
    )
    payload_close_type = str(payload.get("close_type") or "").strip().lower()
    raw = payload_close_type or str(allocation.close_type or "").strip().lower() or event_type

    if raw == "cause_pending":
        return "cause_pending" if event_type in {"", "close"} else "conflicting"
    if raw in _EXPIRY_CLOSE_TYPES:
        return "expiry" if event_type in {"", "close", "expire_close"} else "conflicting"
    if raw == "assignment":
        return (
            "assignment"
            if side == "short" and event_type in {"", "close", "assignment"}
            else "conflicting"
        )
    if raw == "exercise":
        return (
            "exercise"
            if side == "long" and event_type in {"", "close", "exercise"}
            else "conflicting"
        )
    if raw == "buy_to_close":
        return (
            "buy_to_close"
            if side == "short" and event_type in {"", "close"}
            else "conflicting"
        )
    if raw == "sell_to_close":
        return (
            "sell_to_close"
            if side == "long" and event_type in {"", "close"}
            else "conflicting"
        )
    if raw == "close":
        if event_type not in {"", "close"}:
            return "conflicting"
        if side == "short":
            return "buy_to_close"
        if side == "long":
            return "sell_to_close"
    return "conflicting"


def _physical_settlement_cash_invalid(
    allocation: OptionEconomicAllocation,
    close_event: TradeEvent | None,
) -> bool:
    if close_event is not None:
        price = close_event.price
        event_type = close_event.event_type
        payload = close_event.raw_payload if isinstance(close_event.raw_payload, dict) else {}
        close_type = str(payload.get("close_type") or event_type).strip().lower()
    else:
        price = allocation.close_price
        event_type = ""
        close_type = str(allocation.close_type or "").strip().lower()
    if price == 0:
        return False
    return event_type in {"assignment", "exercise", "expire_close"} or (
        (event_type in CLOSE_EVENT_TYPES or not event_type) and close_type in _ZERO_PRINCIPAL_CLOSE_TYPES
    )


def _expiration_end_ms(expiration_ymd: str) -> int:
    expiration = date.fromisoformat(expiration_ymd)
    return int(
        datetime.combine(
            expiration + timedelta(days=1),
            time.min,
            tzinfo=_REPORTING_TIMEZONE,
        ).timestamp()
        * 1000
    )


def _occupied_capital_for_lot(lot: PositionLot, *, contracts: int) -> tuple[Decimal | None, set[str]]:
    if contracts <= 0:
        return None, {"capital_identity_missing"}
    multiplier = to_decimal(lot.multiplier, field_name="multiplier")
    if lot.position_side == "short":
        basis = to_decimal(lot.contract_key.strike, field_name="strike") * multiplier
    else:
        basis = to_decimal(lot.premium_open, field_name="premium") * multiplier
    occupied = quantize_money(basis * Decimal(contracts))
    if occupied <= 0:
        return occupied, {"capital_non_positive"}
    return occupied, set()


def _extract_research_fields(lot: PositionLot, open_event: TradeEvent) -> dict[str, Any]:
    raw = open_event.raw_payload if isinstance(open_event.raw_payload, Mapping) else {}
    evidence = raw.get("opening_research_evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    out: dict[str, Any] = {name: None for name in _RESEARCH_FIELDS}
    for name in _RESEARCH_FIELDS:
        if name in evidence and evidence[name] is not None:
            out[name] = evidence[name]
    if out["opening_dte"] is None:
        try:
            open_date = datetime.fromtimestamp(lot.opened_at_ms / 1000, tz=_REPORTING_TIMEZONE).date()
            exp_date = date.fromisoformat(lot.contract_key.expiration_ymd)
            dte = (exp_date - open_date).days
            if dte >= 0:
                out["opening_dte"] = dte
        except (OverflowError, OSError, TypeError, ValueError):
            out["opening_dte"] = None
    return out


def _failed_cohort_fact(
    lot: PositionLot,
    *,
    membership: OptionStrategyMembership,
    missing: tuple[str, ...],
) -> CohortShareFact:
    return CohortShareFact(
        fact_id=f"failed:{lot.lot_id}",
        open_lot_id=lot.lot_id,
        open_event_id=lot.open_event_id,
        terminal_event_id=None,
        account=lot.contract_key.account,
        broker=lot.contract_key.broker,
        symbol=lot.contract_key.underlying_symbol,
        currency=lot.currency,
        membership=membership,
        opened_at_ms=lot.opened_at_ms,
        terminal_at_ms=None,
        expiration_ymd=lot.contract_key.expiration_ymd,
        terminal_kind=None,
        state="failed",
        strike=to_decimal(lot.contract_key.strike, field_name="strike"),
        multiplier=to_decimal(lot.multiplier, field_name="multiplier"),
        contracts=lot.contracts_opened,
        opening_gross_cash=_opening_gross(lot, lot.contracts_opened),
        opening_fee_cash=None,
        opening_net_cash=None,
        subsequent_gross_cash=None,
        subsequent_fee_cash=None,
        subsequent_net_cash=None,
        cumulative_net_cash=None,
        occupied_capital=None,
        holding_days=None,
        capital_days=None,
        effective_end_at_ms=None,
        opening_gross_missing=missing,
        opening_fee_missing=missing,
        subsequent_gross_missing=missing,
        subsequent_fee_missing=missing,
        capital_missing=missing,
        lifecycle_missing=missing,
        lot_missing=missing,
        status=CohortQualityStatus.INCOMPLETE,
        missing=missing,
        research={name: None for name in _RESEARCH_FIELDS},
    )


def _terminated_cohort_fact(
    lot: PositionLot,
    allocation: OptionEconomicAllocation,
    *,
    close_event: TradeEvent | None,
    membership: OptionStrategyMembership,
    lot_missing: tuple[str, ...],
    window: OpeningCohortWindow,
    research: Mapping[str, Any],
    opening_gross_override: Decimal | None = None,
) -> CohortShareFact:
    terminal_kind = _terminal_kind(allocation, close_event)
    opening_fee_missing = set(_fee_missing(allocation.allocated_open_fee))
    subsequent_fee_missing = set(
        _fee_missing(allocation.close_fee, exercise=terminal_kind == "exercise")
    )
    subsequent_gross_missing: set[str] = set()
    lifecycle_missing: set[str] = set()
    if terminal_kind == "conflicting":
        lifecycle_missing.add("terminal_evidence_conflict")
    elif terminal_kind == "cause_pending":
        lifecycle_missing.add("close_reason_pending")
        if close_event is None or close_event.price != 0:
            subsequent_gross_missing.add("close_reason_pending")
    if _physical_settlement_cash_invalid(allocation, close_event):
        subsequent_gross_missing.add("physical_settlement_option_cash_invalid")

    opening_gross = (
        opening_gross_override
        if opening_gross_override is not None
        else allocation.open_amount_gross
    )
    opening_fee = _signed_actual_fee(allocation.allocated_open_fee)
    opening_net = quantize_money(opening_gross + opening_fee) if opening_fee is not None else None

    subsequent_gross = None if subsequent_gross_missing else allocation.close_amount_gross
    subsequent_fee = _signed_actual_fee(allocation.close_fee)
    subsequent_net = (
        quantize_money(subsequent_gross + subsequent_fee)
        if subsequent_gross is not None and subsequent_fee is not None
        else None
    )
    cumulative_net = (
        quantize_money(opening_net + subsequent_net)
        if opening_net is not None and subsequent_net is not None
        else None
    )

    occupied, capital_missing = _occupied_capital_for_lot(lot, contracts=allocation.contracts)
    if allocation.closed_at_ms < lot.opened_at_ms:
        capital_missing.add("capital_identity_missing")
    holding_days: Decimal | None = None
    capital_days: Decimal | None = None
    if occupied is not None and not capital_missing:
        duration_ms = max(Decimal(allocation.closed_at_ms - lot.opened_at_ms), MILLISECONDS_PER_DAY)
        holding_days = (duration_ms / MILLISECONDS_PER_DAY).quantize(_DAYS_QUANTUM)
        capital_days = (occupied * duration_ms / MILLISECONDS_PER_DAY).quantize(CAPITAL_DAYS_QUANTUM)

    all_missing = tuple(
        sorted(
            {
                *lot_missing,
                *opening_fee_missing,
                *subsequent_gross_missing,
                *subsequent_fee_missing,
                *capital_missing,
                *lifecycle_missing,
            }
        )
    )
    return CohortShareFact(
        fact_id=allocation.allocation_id,
        open_lot_id=lot.lot_id,
        open_event_id=allocation.open_event_id,
        terminal_event_id=allocation.close_event_id,
        account=lot.contract_key.account,
        broker=lot.contract_key.broker,
        symbol=lot.contract_key.underlying_symbol,
        currency=lot.currency,
        membership=membership,
        opened_at_ms=lot.opened_at_ms,
        terminal_at_ms=allocation.closed_at_ms,
        expiration_ymd=lot.contract_key.expiration_ymd,
        terminal_kind=terminal_kind,
        state="terminated",
        strike=to_decimal(lot.contract_key.strike, field_name="strike"),
        multiplier=to_decimal(lot.multiplier, field_name="multiplier"),
        contracts=allocation.contracts,
        opening_gross_cash=opening_gross,
        opening_fee_cash=opening_fee,
        opening_net_cash=opening_net,
        subsequent_gross_cash=subsequent_gross,
        subsequent_fee_cash=subsequent_fee,
        subsequent_net_cash=subsequent_net,
        cumulative_net_cash=cumulative_net,
        occupied_capital=occupied,
        holding_days=holding_days,
        capital_days=capital_days,
        effective_end_at_ms=allocation.closed_at_ms,
        opening_fee_missing=tuple(sorted(opening_fee_missing)),
        subsequent_gross_missing=tuple(sorted(subsequent_gross_missing)),
        subsequent_fee_missing=tuple(sorted(subsequent_fee_missing)),
        capital_missing=tuple(sorted(capital_missing)),
        lifecycle_missing=tuple(sorted(lifecycle_missing)),
        lot_missing=lot_missing,
        status=CohortQualityStatus.INCOMPLETE if all_missing else CohortQualityStatus.OBSERVED,
        missing=all_missing,
        research=research,
    )


def _residual_cohort_fact(
    lot: PositionLot,
    open_event: TradeEvent,
    admitted: Sequence[OptionEconomicAllocation],
    *,
    remaining: int,
    membership: OptionStrategyMembership,
    lot_missing: tuple[str, ...],
    window: OpeningCohortWindow,
    research: Mapping[str, Any],
    opening_gross_override: Decimal | None = None,
) -> CohortShareFact:
    total_open_gross = _opening_gross(lot, lot.contracts_opened)
    opening_gross = (
        opening_gross_override
        if opening_gross_override is not None
        else quantize_money(
            total_open_gross - sum((item.open_amount_gross for item in admitted), Decimal(0))
        )
    )
    total_open_fee = fee_fact_for_event(open_event)
    opening_fee_missing = set(_fee_missing(total_open_fee))
    opening_fee: Decimal | None = None
    opening_net: Decimal | None = None
    if not opening_fee_missing:
        assert total_open_fee.amount is not None
        allocated = sum(
            (item.allocated_open_fee.amount or Decimal(0) for item in admitted),
            Decimal(0),
        )
        residual_fee_abs = quantize_money(total_open_fee.amount - allocated)
        if residual_fee_abs < 0:
            raise PerformanceScopeError("opening fee allocations do not conserve")
        opening_fee = quantize_money(-residual_fee_abs)
        opening_net = quantize_money(opening_gross + opening_fee)

    exp_end = _expiration_end_ms(lot.contract_key.expiration_ymd)
    unresolved = exp_end <= window.observation_end_exclusive_ms
    state = "unresolved_after_expiry" if unresolved else "open"

    occupied, capital_missing = _occupied_capital_for_lot(lot, contracts=remaining)
    if window.observation_end_exclusive_ms < lot.opened_at_ms:
        capital_missing.add("capital_identity_missing")
    if unresolved:
        capital_missing.add("terminal_evidence_missing")
    holding_days: Decimal | None = None
    capital_days: Decimal | None = None
    if occupied is not None and not capital_missing:
        elapsed_ms = Decimal(window.observation_end_exclusive_ms - lot.opened_at_ms)
        holding_days = (elapsed_ms / MILLISECONDS_PER_DAY).quantize(_DAYS_QUANTUM)
        capital_days = (occupied * elapsed_ms / MILLISECONDS_PER_DAY).quantize(CAPITAL_DAYS_QUANTUM)

    lifecycle_missing = {"terminal_evidence_missing"} if unresolved else set()
    all_missing = tuple(
        sorted(
            {
                *lot_missing,
                *opening_fee_missing,
                *capital_missing,
                *lifecycle_missing,
            }
        )
    )
    return CohortShareFact(
        fact_id=f"residual:{lot.lot_id}:{window.observation_end_exclusive_ms}",
        open_lot_id=lot.lot_id,
        open_event_id=lot.open_event_id,
        terminal_event_id=None,
        account=lot.contract_key.account,
        broker=lot.contract_key.broker,
        symbol=lot.contract_key.underlying_symbol,
        currency=lot.currency,
        membership=membership,
        opened_at_ms=lot.opened_at_ms,
        terminal_at_ms=None,
        expiration_ymd=lot.contract_key.expiration_ymd,
        terminal_kind=None,
        state=state,
        strike=to_decimal(lot.contract_key.strike, field_name="strike"),
        multiplier=to_decimal(lot.multiplier, field_name="multiplier"),
        contracts=remaining,
        opening_gross_cash=opening_gross,
        opening_fee_cash=opening_fee,
        opening_net_cash=opening_net,
        subsequent_gross_cash=Decimal("0"),
        subsequent_fee_cash=Decimal("0"),
        subsequent_net_cash=Decimal("0"),
        cumulative_net_cash=opening_net,
        occupied_capital=occupied,
        holding_days=holding_days,
        capital_days=capital_days,
        effective_end_at_ms=None if unresolved else window.observation_end_exclusive_ms,
        opening_fee_missing=tuple(sorted(opening_fee_missing)),
        capital_missing=tuple(sorted(capital_missing)),
        lifecycle_missing=tuple(sorted(lifecycle_missing)),
        lot_missing=lot_missing,
        status=CohortQualityStatus.INCOMPLETE if all_missing else CohortQualityStatus.OBSERVED,
        missing=all_missing,
        research=research,
    )


@dataclass(frozen=True)
class _ShareCnyFacts:
    opening_gross_cny: Decimal | None
    opening_gross_missing: tuple[str, ...]
    opening_fee_cny: Decimal | None
    opening_fee_missing: tuple[str, ...]
    subsequent_gross_cny: Decimal | None
    subsequent_gross_missing: tuple[str, ...]
    subsequent_fee_cny: Decimal | None
    subsequent_fee_missing: tuple[str, ...]
    capital_fx_rate: Decimal | None
    capital_fx_missing: tuple[str, ...]

    @property
    def opening_net_cny(self) -> Decimal | None:
        if self.opening_gross_cny is None or self.opening_fee_cny is None:
            return None
        return quantize_money(self.opening_gross_cny + self.opening_fee_cny)

    @property
    def opening_net_missing(self) -> tuple[str, ...]:
        return tuple(sorted({*self.opening_gross_missing, *self.opening_fee_missing}))

    @property
    def subsequent_net_cny(self) -> Decimal | None:
        if self.subsequent_gross_cny is None or self.subsequent_fee_cny is None:
            return None
        return quantize_money(self.subsequent_gross_cny + self.subsequent_fee_cny)

    @property
    def subsequent_net_missing(self) -> tuple[str, ...]:
        return tuple(sorted({*self.subsequent_gross_missing, *self.subsequent_fee_missing}))

    @property
    def cumulative_net_cny(self) -> Decimal | None:
        if self.opening_net_cny is None or self.subsequent_net_cny is None:
            return None
        return quantize_money(self.opening_net_cny + self.subsequent_net_cny)

    @property
    def cumulative_net_missing(self) -> tuple[str, ...]:
        return tuple(sorted({*self.opening_net_missing, *self.subsequent_net_missing}))


def _validate_v5_cash_fact_cny(
    event: TradeEvent | None,
    *,
    fact_kind: str,
    observation_end_exclusive_ms: int,
) -> tuple[Decimal | None, Decimal | None, str | None, str | None]:
    """Validate one cash fact's CNY conversion under v5 quote-cutoff & zero_identity rules.

    Returns (amount_cny, validated_fx_rate_or_none, method_or_none, issue_or_none).
    - Always runs validate_observed_cash_conversion first (verifies identity binding).
    - Identity-verified zero_identity (amount==0, rate=None, rate_timestamp=None) returns
      (Decimal("0.000000"), None, "zero_identity", None) without requiring a quote timestamp.
    - Non-zero foreign cash enforces rate_timestamp_ms < observation_end_exclusive_ms.
    """
    if event is None:
        return None, None, None, "cash_conversion_event_missing"
    cash_fact = next(
        (item for item in cash_facts_for_trade_event(event) if item.fact_kind == fact_kind),
        None,
    )
    if cash_fact is None or cash_fact.amount is None or not cash_fact.currency:
        return None, None, None, "option_cash_missing"
    conversion = cash_fact.cash_conversion
    if not isinstance(conversion, Mapping):
        if cash_fact.currency == "CNY":
            return quantize_money(cash_fact.amount), Decimal(1), "cny_identity", None
        return None, None, None, "cash_conversion_missing"
    status = str(conversion.get("status") or "").strip().lower()
    if status != "observed":
        state = "pending" if status == "pending" else "invalid"
        return None, None, None, f"cash_conversion_{state}"
    amount_cny, issue = validate_observed_cash_conversion(
        conversion,
        cash_fact_id=cash_fact.fact_id,
        native_amount=cash_fact.amount,
        native_currency=cash_fact.currency,
        effective_at_ms=cash_fact.effective_at_ms,
    )
    if amount_cny is None or issue is not None:
        return None, None, None, f"cash_conversion_corrupt:{issue or 'unknown'}"
    method = str(conversion.get("method") or "").strip()
    if cash_fact.amount == 0:
        # Identity-verified zero_identity requires no FX quote timestamp.
        return Decimal("0.000000"), None, method, None
    if cash_fact.currency == "CNY":
        return amount_cny, Decimal(1), method, None
    # Non-zero foreign cash: enforce v5 quote-time cutoff strictly before observation_end_exclusive_ms.
    rate_timestamp_ms = cash_conversion_timestamp_ms(conversion.get("rate_timestamp"))
    if rate_timestamp_ms is None:
        return None, None, method, "cash_conversion_corrupt:rate_timestamp_invalid"
    if rate_timestamp_ms >= int(observation_end_exclusive_ms):
        return None, None, method, "cash_conversion_after_observation_date"
    fx_rate = to_decimal(conversion.get("fx_rate"), field_name="fx_rate")
    return amount_cny, fx_rate, method, None


def _validate_opening_capital_fx(
    open_event: TradeEvent | None,
    *,
    currency: str,
    observation_end_exclusive_ms: int,
) -> tuple[Decimal | None, str | None]:
    """Return validated opening FX rate for non-zero foreign capital conversion.

    Rate-less zero_identity credentials are NEVER eligible for non-zero foreign capital.
    """
    if currency == "CNY":
        return Decimal(1), None
    amount_cny, fx_rate, method, issue = _validate_v5_cash_fact_cny(
        open_event,
        fact_kind="option_trade_cash_gross",
        observation_end_exclusive_ms=observation_end_exclusive_ms,
    )
    if issue is not None:
        return None, issue
    if amount_cny is None or method not in FOREIGN_METHODS or fx_rate is None or fx_rate <= 0:
        return None, "cash_conversion_missing"
    return fx_rate, None


def _build_cny_context(
    facts: Sequence[CohortShareFact],
    *,
    all_allocations: Sequence[OptionEconomicAllocation] = (),
    events_by_id: Mapping[str, TradeEvent],
    lots_by_id: Mapping[str, PositionLot],
    opens_by_lot: Mapping[str, TradeEvent],
    observation_end_exclusive_ms: int,
) -> dict[str, _ShareCnyFacts]:
    # Group opening shares per lot for exact cumulative-rounding conservation across partial closes + residual.
    open_gross_parts: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    open_fee_parts: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    close_gross_parts: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    close_fee_parts: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    close_event_ids_needed: set[str] = set()
    fact_by_alloc_id: dict[str, CohortShareFact] = {}

    for fact in facts:
        if fact.state == "failed":
            continue
        open_gross_parts[fact.open_lot_id].append((fact.fact_id, Decimal(fact.contracts)))
        if fact.opening_fee_cash is not None:
            open_fee_parts[fact.open_lot_id].append((fact.fact_id, fact.opening_fee_cash))
        if fact.terminal_event_id:
            close_event_ids_needed.add(fact.terminal_event_id)
            fact_by_alloc_id[fact.fact_id] = fact

    # Preserve ledger-wide cumulative rounding across all allocations sharing a close event
    # (including cross-cohort multi-lot closes).
    allocs_by_close: dict[str, list[OptionEconomicAllocation]] = defaultdict(list)
    for alloc in all_allocations:
        if alloc.close_event_id in close_event_ids_needed and alloc.closed_at_ms < observation_end_exclusive_ms:
            allocs_by_close[alloc.close_event_id].append(alloc)

    for close_event_id in sorted(close_event_ids_needed):
        event_allocs = sorted(
            allocs_by_close.get(close_event_id, ()),
            key=lambda item: (item.closed_at_ms, item.target_lot_id, item.allocation_id),
        )
        if event_allocs:
            for alloc in event_allocs:
                key = alloc.allocation_id
                fact = fact_by_alloc_id.get(key)
                if fact is not None:
                    if fact.subsequent_gross_cash is not None:
                        close_gross_parts[close_event_id].append((fact.fact_id, fact.subsequent_gross_cash))
                    if fact.subsequent_fee_cash is not None:
                        close_fee_parts[close_event_id].append((fact.fact_id, fact.subsequent_fee_cash))
                else:
                    # Out-of-cohort sibling allocation from the same close event still advances cumulative weight.
                    signed_close = (
                        -quantize_money(alloc.close_amount_gross)
                        if alloc.position_side == "short"
                        else quantize_money(alloc.close_amount_gross)
                    )
                    close_gross_parts[close_event_id].append((key, signed_close))
                    if alloc.close_fee.basis == FeeBasis.ACTUAL and alloc.close_fee.amount is not None:
                        close_fee_parts[close_event_id].append((key, quantize_money(-alloc.close_fee.amount)))
        else:
            for fact in facts:
                if fact.state != "failed" and fact.terminal_event_id == close_event_id:
                    if fact.subsequent_gross_cash is not None:
                        close_gross_parts[close_event_id].append((fact.fact_id, fact.subsequent_gross_cash))
                    if fact.subsequent_fee_cash is not None:
                        close_fee_parts[close_event_id].append((fact.fact_id, fact.subsequent_fee_cash))

    open_gross_cny_by_fact: dict[str, Decimal] = {}
    open_gross_err_by_fact: dict[str, str] = {}
    open_fee_cny_by_fact: dict[str, Decimal] = {}
    open_fee_err_by_fact: dict[str, str] = {}
    close_gross_cny_by_fact: dict[str, Decimal] = {}
    close_gross_err_by_fact: dict[str, str] = {}
    close_fee_cny_by_fact: dict[str, Decimal] = {}
    close_fee_err_by_fact: dict[str, str] = {}

    # Allocate opening gross & opening fee CNY with cumulative 6-place ROUND_HALF_UP rounding.
    for lot_id, parts in open_gross_parts.items():
        lot = lots_by_id[lot_id]
        open_event = opens_by_lot.get(lot_id) or events_by_id.get(lot.open_event_id)
        total_cny, _fx, _method, issue = _validate_v5_cash_fact_cny(
            open_event,
            fact_kind="option_trade_cash_gross",
            observation_end_exclusive_ms=observation_end_exclusive_ms,
        )
        if issue is not None or total_cny is None:
            err = issue or "cash_conversion_missing"
            for fact_id, _w in parts:
                open_gross_err_by_fact[fact_id] = err
        else:
            _distribute_cumulative_cny(
                parts,
                total_cny=total_cny,
                total_weight=Decimal(lot.contracts_opened),
                out=open_gross_cny_by_fact,
            )

    for lot_id, parts in open_fee_parts.items():
        lot = lots_by_id[lot_id]
        open_event = opens_by_lot.get(lot_id) or events_by_id.get(lot.open_event_id)
        total_cny, _fx, _method, issue = _validate_v5_cash_fact_cny(
            open_event,
            fact_kind="option_fee_cash",
            observation_end_exclusive_ms=observation_end_exclusive_ms,
        )
        if issue is not None or total_cny is None:
            err = issue or "cash_conversion_missing"
            for fact_id, _w in parts:
                open_fee_err_by_fact[fact_id] = err
        else:
            fee_fact = fee_fact_for_event(open_event) if open_event is not None else None
            total_native = quantize_money(-fee_fact.amount) if (fee_fact and fee_fact.amount is not None) else Decimal(0)
            _distribute_cumulative_cny(
                parts,
                total_cny=total_cny,
                total_weight=total_native,
                out=open_fee_cny_by_fact,
            )

    # Allocate subsequent close gross & close fee CNY using each terminal event's own persisted FX.
    for close_event_id, parts in close_gross_parts.items():
        close_event = events_by_id.get(close_event_id)
        total_cny, _fx, _method, issue = _validate_v5_cash_fact_cny(
            close_event,
            fact_kind="option_trade_cash_gross",
            observation_end_exclusive_ms=observation_end_exclusive_ms,
        )
        if issue is not None or total_cny is None:
            err = issue or "cash_conversion_missing"
            for fact_id, _w in parts:
                close_gross_err_by_fact[fact_id] = err
        else:
            cash_fact = next(
                (i for i in cash_facts_for_trade_event(close_event) if i.fact_kind == "option_trade_cash_gross"),
                None,
            ) if close_event is not None else None
            total_native = cash_fact.amount if (cash_fact and cash_fact.amount is not None) else Decimal(0)
            _distribute_cumulative_cny(
                parts,
                total_cny=total_cny,
                total_weight=total_native,
                out=close_gross_cny_by_fact,
            )

    for close_event_id, parts in close_fee_parts.items():
        close_event = events_by_id.get(close_event_id)
        total_cny, _fx, _method, issue = _validate_v5_cash_fact_cny(
            close_event,
            fact_kind="option_fee_cash",
            observation_end_exclusive_ms=observation_end_exclusive_ms,
        )
        if issue is not None or total_cny is None:
            err = issue or "cash_conversion_missing"
            for fact_id, _w in parts:
                close_fee_err_by_fact[fact_id] = err
        else:
            cash_fact = next(
                (i for i in cash_facts_for_trade_event(close_event) if i.fact_kind == "option_fee_cash"),
                None,
            ) if close_event is not None else None
            total_native = cash_fact.amount if (cash_fact and cash_fact.amount is not None) else Decimal(0)
            _distribute_cumulative_cny(
                parts,
                total_cny=total_cny,
                total_weight=total_native,
                out=close_fee_cny_by_fact,
            )

    # Opening capital FX per lot.
    cap_fx_by_lot: dict[str, tuple[Decimal | None, str | None]] = {}
    for fact in facts:
        if fact.open_lot_id in cap_fx_by_lot:
            continue
        if fact.state == "failed":
            cap_fx_by_lot[fact.open_lot_id] = (None, None)
            continue
        open_event = opens_by_lot.get(fact.open_lot_id) or events_by_id.get(fact.open_event_id)
        cap_fx_by_lot[fact.open_lot_id] = _validate_opening_capital_fx(
            open_event,
            currency=fact.currency,
            observation_end_exclusive_ms=observation_end_exclusive_ms,
        )

    result: dict[str, _ShareCnyFacts] = {}
    for fact in facts:
        if fact.state == "failed":
            result[fact.fact_id] = _ShareCnyFacts(
                opening_gross_cny=None,
                opening_gross_missing=fact.opening_gross_missing,
                opening_fee_cny=None,
                opening_fee_missing=fact.opening_fee_missing,
                subsequent_gross_cny=None,
                subsequent_gross_missing=fact.subsequent_gross_missing,
                subsequent_fee_cny=None,
                subsequent_fee_missing=fact.subsequent_fee_missing,
                capital_fx_rate=None,
                capital_fx_missing=fact.capital_missing,
            )
            continue
        og_missing = set(fact.opening_gross_missing)
        if fact.fact_id in open_gross_err_by_fact:
            og_missing.add(open_gross_err_by_fact[fact.fact_id])
        og_cny = None if og_missing else open_gross_cny_by_fact.get(fact.fact_id)

        of_missing = set(fact.opening_fee_missing)
        if not of_missing and fact.fact_id in open_fee_err_by_fact:
            of_missing.add(open_fee_err_by_fact[fact.fact_id])
        of_cny = None if of_missing else open_fee_cny_by_fact.get(fact.fact_id)

        sg_missing = set(fact.subsequent_gross_missing)
        if fact.terminal_event_id is None:
            sg_cny = Decimal("0.000000") if not sg_missing else None
        else:
            if not sg_missing and fact.fact_id in close_gross_err_by_fact:
                sg_missing.add(close_gross_err_by_fact[fact.fact_id])
            sg_cny = None if sg_missing else close_gross_cny_by_fact.get(fact.fact_id)

        sf_missing = set(fact.subsequent_fee_missing)
        if fact.terminal_event_id is None:
            sf_cny = Decimal("0.000000") if not sf_missing else None
        else:
            if not sf_missing and fact.fact_id in close_fee_err_by_fact:
                sf_missing.add(close_fee_err_by_fact[fact.fact_id])
            sf_cny = None if sf_missing else close_fee_cny_by_fact.get(fact.fact_id)

        cap_fx, cap_fx_err = cap_fx_by_lot[fact.open_lot_id]
        cap_missing = set(fact.capital_missing)
        if not cap_missing and cap_fx_err:
            cap_missing.add(cap_fx_err)
        result[fact.fact_id] = _ShareCnyFacts(
            opening_gross_cny=og_cny,
            opening_gross_missing=tuple(sorted(og_missing)),
            opening_fee_cny=of_cny,
            opening_fee_missing=tuple(sorted(of_missing)),
            subsequent_gross_cny=sg_cny,
            subsequent_gross_missing=tuple(sorted(sg_missing)),
            subsequent_fee_cny=sf_cny,
            subsequent_fee_missing=tuple(sorted(sf_missing)),
            capital_fx_rate=None if cap_missing else cap_fx,
            capital_fx_missing=tuple(sorted(cap_missing)),
        )
    return result


def _distribute_cumulative_cny(
    parts: Sequence[tuple[str, Decimal]],
    *,
    total_cny: Decimal,
    total_weight: Decimal,
    out: dict[str, Decimal],
) -> None:
    if total_cny == 0 or total_weight == 0:
        for fact_id, _weight in parts:
            out[fact_id] = Decimal("0.000000")
        return
    cumulative = Decimal(0)
    previous_cny = Decimal(0)
    for fact_id, weight in parts:
        cumulative += weight
        cumulative_cny = quantize_money(total_cny * cumulative / total_weight)
        out[fact_id] = quantize_money(cumulative_cny - previous_cny)
        previous_cny = cumulative_cny


def _aggregate_cohort_bundle(
    facts: Sequence[CohortShareFact],
    *,
    cny_ctx: Mapping[str, _ShareCnyFacts],
    scoped_missing: Iterable[str] = (),
) -> dict[str, Any]:
    lifecycle = _reduce_lifecycle(facts)
    cashflow = _reduce_cohort_cashflow(facts, cny_ctx=cny_ctx, scoped_missing=scoped_missing)
    income = _reduce_cohort_income(
        facts,
        lifecycle=lifecycle,
        cny_ctx=cny_ctx,
        scoped_missing=scoped_missing,
    )
    trade_quality = _reduce_trade_quality(facts, cny_ctx=cny_ctx)
    capital_efficiency = _reduce_capital_efficiency(
        facts,
        lifecycle=lifecycle,
        income=income,
        cny_ctx=cny_ctx,
        scoped_missing=scoped_missing,
    )
    all_missing = set(scoped_missing)
    for fact in facts:
        all_missing.update(fact.missing)
    for block in cashflow.values():
        for ccy_val in block["by_currency"].values():
            all_missing.update(ccy_val["missing"])
        all_missing.update(block["cny_total"]["missing"])
    for key in ("realized_net_income", "remaining_net_cashflow"):
        block = income[key]
        for ccy_val in block["by_currency"].values():
            all_missing.update(ccy_val["missing"])
        all_missing.update(block["cny_total"]["missing"])
    if income["final_net_income"] is not None:
        for ccy_val in income["final_net_income"]["by_currency"].values():
            all_missing.update(ccy_val["missing"])
        all_missing.update(income["final_net_income"]["cny_total"]["missing"])
    for side in ("sell", "buy"):
        all_missing.update(trade_quality[side]["missing"])
        all_missing.update(trade_quality[side]["lifecycle_missing"])
        all_missing.update(trade_quality[side]["cny_total"]["missing"])
    for ccy_val in capital_efficiency["by_currency"].values():
        all_missing.update(ccy_val["missing"])
    all_missing.update(capital_efficiency["cny_total"]["missing"])

    quality_status = (
        CohortQualityStatus.INCOMPLETE if all_missing else CohortQualityStatus.OBSERVED
    )
    return {
        "lifecycle": lifecycle,
        "cohort_cashflow": cashflow,
        "cohort_income": income,
        "trade_quality": trade_quality,
        "capital_efficiency": capital_efficiency,
        "quality_status": quality_status,
        "quality_missing": tuple(sorted(all_missing)),
    }


def _reduce_lifecycle(facts: Sequence[CohortShareFact]) -> dict[str, Any]:
    opened_lots = len({fact.open_lot_id for fact in facts})
    opened_contracts = sum(fact.contracts for fact in facts)
    terminated_facts = [fact for fact in facts if fact.state == "terminated"]
    terminated_contracts = sum(fact.contracts for fact in terminated_facts)
    remaining_contracts = opened_contracts - terminated_contracts
    closed_contracts = sum(
        fact.contracts
        for fact in terminated_facts
        if fact.terminal_kind in {"buy_to_close", "sell_to_close"}
    )
    expired_contracts = sum(
        fact.contracts for fact in terminated_facts if fact.terminal_kind == "expiry"
    )
    assigned_contracts = sum(
        fact.contracts for fact in terminated_facts if fact.terminal_kind == "assignment"
    )
    exercised_contracts = sum(
        fact.contracts for fact in terminated_facts if fact.terminal_kind == "exercise"
    )
    if opened_contracts == 0:
        completion_rate = None
        lifecycle_status = "empty"
    else:
        completion_rate = (Decimal(terminated_contracts) / Decimal(opened_contracts)).quantize(
            _RATE_QUANTUM
        )
        if terminated_contracts == 0:
            lifecycle_status = "open"
        elif terminated_contracts < opened_contracts:
            lifecycle_status = "partial"
        else:
            lifecycle_status = "completed"
    return {
        "opened_lots": opened_lots,
        "opened_contracts": opened_contracts,
        "terminated_contracts": terminated_contracts,
        "remaining_contracts": remaining_contracts,
        "closed_contracts": closed_contracts,
        "expired_contracts": expired_contracts,
        "assigned_contracts": assigned_contracts,
        "exercised_contracts": exercised_contracts,
        "completion_rate": completion_rate,
        "lifecycle_status": lifecycle_status,
    }


def _money_cell(
    amount: Decimal | None,
    missing: Iterable[str],
    *,
    currency: str | None = None,
) -> dict[str, Any]:
    missing_tuple = tuple(sorted(set(missing)))
    cell: dict[str, Any] = {
        "amount": None if missing_tuple else quantize_money(amount if amount is not None else Decimal(0)),
        "status": CohortQualityStatus.INCOMPLETE if missing_tuple else CohortQualityStatus.OBSERVED,
        "missing": missing_tuple,
    }
    if currency is not None:
        return {"currency": currency, **cell}
    return cell


def _reduce_cohort_cashflow(
    facts: Sequence[CohortShareFact],
    *,
    cny_ctx: Mapping[str, _ShareCnyFacts],
    scoped_missing: Iterable[str],
) -> dict[str, Any]:
    currencies = sorted({fact.currency for fact in facts})
    scoped_set = set(scoped_missing)

    def build_field(
        native_fn,
        native_missing_fn,
        cny_fn,
        cny_missing_fn,
    ) -> dict[str, Any]:
        by_currency: dict[str, dict[str, Any]] = {}
        for ccy in currencies:
            ccy_facts = [fact for fact in facts if fact.currency == ccy]
            missing = set(scoped_set)
            total = Decimal(0)
            for fact in ccy_facts:
                m = native_missing_fn(fact)
                missing.update(m)
                val = native_fn(fact)
                if val is None:
                    if not m:
                        missing.add("option_cash_missing")
                else:
                    total += val
            by_currency[ccy] = _money_cell(total, missing)

        cny_missing = set(scoped_set)
        cny_total = Decimal(0)
        for fact in facts:
            cf = cny_ctx[fact.fact_id]
            m = cny_missing_fn(cf)
            cny_missing.update(m)
            val = cny_fn(cf)
            if val is None:
                if not m:
                    cny_missing.add("cash_conversion_missing")
            else:
                cny_total += val
        return {
            "by_currency": by_currency,
            "cny_total": _money_cell(cny_total, cny_missing, currency="CNY"),
        }

    return {
        "opening_gross_cashflow": build_field(
            lambda f: None if f.opening_gross_missing else f.opening_gross_cash,
            lambda f: f.opening_gross_missing,
            lambda c: c.opening_gross_cny,
            lambda c: c.opening_gross_missing,
        ),
        "opening_fees": build_field(
            lambda f: f.opening_fee_cash,
            lambda f: f.opening_fee_missing,
            lambda c: c.opening_fee_cny,
            lambda c: c.opening_fee_missing,
        ),
        "opening_net_cashflow": build_field(
            lambda f: f.opening_net_cash,
            lambda f: (*f.opening_gross_missing, *f.opening_fee_missing),
            lambda c: c.opening_net_cny,
            lambda c: c.opening_net_missing,
        ),
        "subsequent_gross_cashflow": build_field(
            lambda f: f.subsequent_gross_cash,
            lambda f: f.subsequent_gross_missing,
            lambda c: c.subsequent_gross_cny,
            lambda c: c.subsequent_gross_missing,
        ),
        "subsequent_fees": build_field(
            lambda f: f.subsequent_fee_cash,
            lambda f: f.subsequent_fee_missing,
            lambda c: c.subsequent_fee_cny,
            lambda c: c.subsequent_fee_missing,
        ),
        "subsequent_net_cashflow": build_field(
            lambda f: f.subsequent_net_cash,
            lambda f: (*f.subsequent_gross_missing, *f.subsequent_fee_missing),
            lambda c: c.subsequent_net_cny,
            lambda c: c.subsequent_net_missing,
        ),
        "cumulative_net_cashflow": build_field(
            lambda f: f.cumulative_net_cash,
            lambda f: (
                *f.opening_gross_missing,
                *f.opening_fee_missing,
                *f.subsequent_gross_missing,
                *f.subsequent_fee_missing,
            ),
            lambda c: c.cumulative_net_cny,
            lambda c: c.cumulative_net_missing,
        ),
    }


def _reduce_cohort_income(
    facts: Sequence[CohortShareFact],
    *,
    lifecycle: Mapping[str, Any],
    cny_ctx: Mapping[str, _ShareCnyFacts],
    scoped_missing: Iterable[str],
) -> dict[str, Any]:
    currencies = sorted({fact.currency for fact in facts})
    scoped_set = set(scoped_missing)

    def build_split(target_state: str, *, require_resolved_cause: bool = False) -> dict[str, Any]:
        by_currency: dict[str, dict[str, Any]] = {}
        for ccy in currencies:
            ccy_facts = [fact for fact in facts if fact.currency == ccy]
            unresolved = [fact for fact in ccy_facts if fact.state in {"unresolved_after_expiry", "failed"}]
            selected = [fact for fact in ccy_facts if fact.state == target_state]
            missing = set(scoped_set)
            for item in unresolved:
                missing.update(
                    r
                    for r in (*item.lifecycle_missing, *item.lot_missing, *item.opening_fee_missing)
                    if r in {"terminal_evidence_missing", "terminal_evidence_conflict"} or r in _ECONOMIC_FAILURES
                )
            total = Decimal(0)
            for fact in selected:
                fact_cash_missing = (
                    *fact.opening_gross_missing,
                    *fact.opening_fee_missing,
                    *fact.subsequent_gross_missing,
                    *fact.subsequent_fee_missing,
                )
                missing.update(fact_cash_missing)
                if require_resolved_cause:
                    missing.update(fact.lifecycle_missing)
                if fact.cumulative_net_cash is None:
                    if not fact_cash_missing:
                        missing.add("option_cash_missing")
                else:
                    total += fact.cumulative_net_cash
            by_currency[ccy] = _money_cell(total, missing)

        cny_missing = set(scoped_set)
        cny_total = Decimal(0)
        for item in facts:
            if item.state in {"unresolved_after_expiry", "failed"}:
                cny_missing.update(
                    r
                    for r in (*item.lifecycle_missing, *item.lot_missing, *item.opening_fee_missing)
                    if r in {"terminal_evidence_missing", "terminal_evidence_conflict"} or r in _ECONOMIC_FAILURES
                )
        for fact in facts:
            if fact.state != target_state:
                continue
            cf = cny_ctx[fact.fact_id]
            cny_missing.update(cf.cumulative_net_missing)
            if require_resolved_cause:
                cny_missing.update(fact.lifecycle_missing)
            if cf.cumulative_net_cny is None:
                if not cf.cumulative_net_missing:
                    cny_missing.add("cash_conversion_missing")
            else:
                cny_total += cf.cumulative_net_cny
        return {
            "by_currency": by_currency,
            "cny_total": _money_cell(cny_total, cny_missing, currency="CNY"),
        }

    realized = build_split("terminated", require_resolved_cause=False)
    remaining = build_split("open", require_resolved_cause=False)
    final = (
        build_split("terminated", require_resolved_cause=True)
        if lifecycle["lifecycle_status"] == "completed"
        else None
    )
    return {
        "realized_net_income": realized,
        "remaining_net_cashflow": remaining,
        "final_net_income": final,
    }


def _reduce_trade_quality(
    facts: Sequence[CohortShareFact],
    *,
    cny_ctx: Mapping[str, _ShareCnyFacts],
) -> dict[str, Any]:
    return {
        "sell": _reduce_side_trade_quality(facts, side="sell", cny_ctx=cny_ctx),
        "buy": _reduce_side_trade_quality(facts, side="buy", cny_ctx=cny_ctx),
    }


def _reduce_side_trade_quality(
    facts: Sequence[CohortShareFact],
    *,
    side: str,
    cny_ctx: Mapping[str, _ShareCnyFacts],
) -> dict[str, Any]:
    side_facts = [fact for fact in facts if fact.leg_type.startswith(f"{side}_")]
    # Unresolved/failed facts also degrade lifecycle completeness.
    terminated_or_unresolved = [
        fact
        for fact in side_facts
        if fact.state in {"terminated", "unresolved_after_expiry", "failed"}
    ]

    # 1. Lifecycle-outcome rates (depends ONLY on complete resolved lifecycle evidence, NOT fees).
    resolved_kinds = {"buy_to_close", "sell_to_close", "expiry", "assignment", "exercise"}
    lc_complete: list[CohortShareFact] = []
    lc_excluded_incomplete = 0
    lc_missing: set[str] = set()
    for fact in terminated_or_unresolved:
        if fact.state == "terminated" and fact.terminal_kind in resolved_kinds and not fact.lifecycle_missing:
            lc_complete.append(fact)
        else:
            lc_excluded_incomplete += fact.contracts
            lc_missing.update(fact.lifecycle_missing or fact.lot_missing or ("terminal_evidence_missing",))

    lc_total_contracts = sum(fact.contracts for fact in lc_complete)
    if lc_total_contracts > 0:
        expiry_rate = (
            Decimal(sum(f.contracts for f in lc_complete if f.terminal_kind == "expiry"))
            / Decimal(lc_total_contracts)
        ).quantize(_RATE_QUANTUM)
        early_close_rate = (
            Decimal(
                sum(
                    f.contracts
                    for f in lc_complete
                    if f.terminal_kind in {"buy_to_close", "sell_to_close"}
                )
            )
            / Decimal(lc_total_contracts)
        ).quantize(_RATE_QUANTUM)
    else:
        expiry_rate = None
        early_close_rate = None

    if side == "sell":
        sell_put_total = sum(f.contracts for f in lc_complete if f.leg_type == "sell_put")
        sell_call_total = sum(f.contracts for f in lc_complete if f.leg_type == "sell_call")
        put_assignment_rate = (
            (
                Decimal(
                    sum(
                        f.contracts
                        for f in lc_complete
                        if f.leg_type == "sell_put" and f.terminal_kind == "assignment"
                    )
                )
                / Decimal(sell_put_total)
            ).quantize(_RATE_QUANTUM)
            if sell_put_total > 0
            else None
        )
        call_assignment_rate = (
            (
                Decimal(
                    sum(
                        f.contracts
                        for f in lc_complete
                        if f.leg_type == "sell_call" and f.terminal_kind == "assignment"
                    )
                )
                / Decimal(sell_call_total)
            ).quantize(_RATE_QUANTUM)
            if sell_call_total > 0
            else None
        )
        put_assignment_status = (
            CohortQualityStatus.INCOMPLETE
            if any(f.leg_type == "sell_put" for f in terminated_or_unresolved if f not in lc_complete)
            else CohortQualityStatus.OBSERVED
            if sell_put_total > 0
            else CohortQualityStatus.NOT_APPLICABLE
        )
        call_assignment_status = (
            CohortQualityStatus.INCOMPLETE
            if any(f.leg_type == "sell_call" for f in terminated_or_unresolved if f not in lc_complete)
            else CohortQualityStatus.OBSERVED
            if sell_call_total > 0
            else CohortQualityStatus.NOT_APPLICABLE
        )
    else:
        put_assignment_rate = None
        call_assignment_rate = None
        put_assignment_status = CohortQualityStatus.NOT_APPLICABLE
        call_assignment_status = CohortQualityStatus.NOT_APPLICABLE

    if lc_missing:
        lc_status = CohortQualityStatus.INCOMPLETE
    elif lc_total_contracts == 0:
        lc_status = CohortQualityStatus.NOT_APPLICABLE
    else:
        lc_status = CohortQualityStatus.OBSERVED

    # 2. Option-PnL quality metrics (complete cash + actual fees + resolved terminal kind; excludes buy exercise).
    pnl_complete: list[CohortShareFact] = []
    pnl_excluded_incomplete = 0
    pnl_excluded_exercised = 0
    pnl_missing: set[str] = set()
    for fact in terminated_or_unresolved:
        if side == "buy" and fact.state == "terminated" and fact.terminal_kind == "exercise" and not fact.lifecycle_missing:
            pnl_excluded_exercised += fact.contracts
            continue
        fact_pnl_missing = (
            *fact.opening_gross_missing,
            *fact.opening_fee_missing,
            *fact.subsequent_gross_missing,
            *fact.subsequent_fee_missing,
            *fact.lifecycle_missing,
        )
        if (
            fact.state == "terminated"
            and fact.terminal_kind in resolved_kinds
            and not fact_pnl_missing
            and fact.cumulative_net_cash is not None
        ):
            pnl_complete.append(fact)
        else:
            pnl_excluded_incomplete += fact.contracts
            pnl_missing.update(fact_pnl_missing or fact.lot_missing or ("option_cash_missing",))

    win_c = sum(f.contracts for f in pnl_complete if (f.cumulative_net_cash or Decimal(0)) > 0)
    loss_c = sum(f.contracts for f in pnl_complete if (f.cumulative_net_cash or Decimal(0)) < 0)
    be_c = sum(f.contracts for f in pnl_complete if (f.cumulative_net_cash or Decimal(0)) == 0)
    eligible_c = win_c + loss_c + be_c
    win_rate = (
        (Decimal(win_c) / Decimal(eligible_c)).quantize(_RATE_QUANTUM)
        if eligible_c > 0
        else None
    )

    currencies = sorted({f.currency for f in terminated_or_unresolved})
    by_currency: dict[str, dict[str, Any]] = {}
    for ccy in currencies:
        ccy_all = [f for f in terminated_or_unresolved if f.currency == ccy]
        ccy_complete = [f for f in pnl_complete if f.currency == ccy]
        ccy_excluded_ex = sum(
            f.contracts
            for f in ccy_all
            if side == "buy" and f.state == "terminated" and f.terminal_kind == "exercise" and not f.lifecycle_missing
        )
        ccy_incomplete_facts = [
            f
            for f in ccy_all
            if f not in ccy_complete
            and not (side == "buy" and f.state == "terminated" and f.terminal_kind == "exercise" and not f.lifecycle_missing)
        ]
        ccy_excluded_inc = sum(f.contracts for f in ccy_incomplete_facts)
        ccy_missing: set[str] = set()
        for f in ccy_incomplete_facts:
            ccy_missing.update(
                (
                    *f.opening_gross_missing,
                    *f.opening_fee_missing,
                    *f.subsequent_gross_missing,
                    *f.subsequent_fee_missing,
                    *f.lifecycle_missing,
                )
                or f.lot_missing
                or ("option_cash_missing",)
            )
        by_currency[ccy] = _compute_pnl_quality_metrics(
            [(f.contracts, f.cumulative_net_cash) for f in ccy_complete if f.cumulative_net_cash is not None],
            excluded_incomplete_contracts=ccy_excluded_inc,
            excluded_exercised_contracts=ccy_excluded_ex,
            missing=ccy_missing,
        )

    # Qualified CNY trade quality (requires every PnL-eligible share to have valid persisted CNY).
    cny_pairs: list[tuple[int, Decimal]] = []
    cny_missing = set(pnl_missing)
    cny_excluded_inc = pnl_excluded_incomplete
    for f in pnl_complete:
        cf = cny_ctx[f.fact_id]
        if cf.cumulative_net_cny is None or cf.cumulative_net_missing:
            cny_excluded_inc += f.contracts
            cny_missing.update(cf.cumulative_net_missing or ("cash_conversion_missing",))
        else:
            cny_pairs.append((f.contracts, cf.cumulative_net_cny))
    cny_quality = _compute_pnl_quality_metrics(
        cny_pairs,
        excluded_incomplete_contracts=cny_excluded_inc,
        excluded_exercised_contracts=pnl_excluded_exercised,
        missing=cny_missing,
    )
    if cny_missing:
        # Fail-closed CNY aggregates when any FX or cash evidence is incomplete.
        cny_quality = {
            **cny_quality,
            "avg_win_per_contract": None,
            "avg_loss_per_contract": None,
            "payoff_ratio": None,
            "payoff_ratio_reason": "incomplete_evidence",
            "expectancy_per_contract": None,
            "profit_factor": None,
            "profit_factor_reason": "incomplete_evidence",
            "max_loss_per_contract": None,
            "status": CohortQualityStatus.INCOMPLETE,
            "missing": tuple(sorted(cny_missing)),
        }

    overall_missing = tuple(sorted(pnl_missing))
    if pnl_missing:
        overall_status = CohortQualityStatus.INCOMPLETE
    elif eligible_c == 0:
        overall_status = CohortQualityStatus.NOT_APPLICABLE
    else:
        overall_status = CohortQualityStatus.OBSERVED

    return {
        "winning_contracts": win_c,
        "losing_contracts": loss_c,
        "breakeven_contracts": be_c,
        "eligible_contracts": eligible_c,
        "excluded_incomplete_contracts": pnl_excluded_incomplete,
        "excluded_exercised_contracts": pnl_excluded_exercised,
        "win_rate": win_rate,
        "put_assignment_rate": put_assignment_rate,
        "put_assignment_rate_status": put_assignment_status,
        "call_assignment_rate": call_assignment_rate,
        "call_assignment_rate_status": call_assignment_status,
        "expiry_rate": expiry_rate,
        "early_close_rate": early_close_rate,
        "lifecycle_excluded_incomplete_contracts": lc_excluded_incomplete,
        "lifecycle_status_quality": lc_status,
        "lifecycle_missing": tuple(sorted(lc_missing)),
        "by_currency": by_currency,
        "cny_total": {"currency": "CNY", **cny_quality},
        "disclaimer": _SELL_QUALITY_DISCLAIMER if side == "sell" else _BUY_QUALITY_DISCLAIMER,
        "status": overall_status,
        "missing": overall_missing,
    }


def _compute_pnl_quality_metrics(
    slices: Sequence[tuple[int, Decimal]],
    *,
    excluded_incomplete_contracts: int,
    excluded_exercised_contracts: int,
    missing: Iterable[str],
) -> dict[str, Any]:
    missing_tuple = tuple(sorted(set(missing)))
    win_contracts = 0
    loss_contracts = 0
    be_contracts = 0
    total_win = Decimal(0)
    total_loss = Decimal(0)  # negative sum
    max_loss_per_contract: Decimal | None = None

    for contracts, net_amount in slices:
        if net_amount > 0:
            win_contracts += contracts
            total_win += net_amount
        elif net_amount < 0:
            loss_contracts += contracts
            total_loss += net_amount
            loss_per_c = quantize_money((-net_amount) / Decimal(contracts))
            if max_loss_per_contract is None or loss_per_c > max_loss_per_contract:
                max_loss_per_contract = loss_per_c
        else:
            be_contracts += contracts

    eligible = win_contracts + loss_contracts + be_contracts
    win_rate = (
        (Decimal(win_contracts) / Decimal(eligible)).quantize(_RATE_QUANTUM)
        if eligible > 0
        else None
    )
    avg_win = (
        quantize_money(total_win / Decimal(win_contracts))
        if win_contracts > 0
        else None
    )
    avg_loss = (
        quantize_money((-total_loss) / Decimal(loss_contracts))
        if loss_contracts > 0
        else None
    )
    expectancy = (
        quantize_money((total_win + total_loss) / Decimal(eligible))
        if eligible > 0
        else None
    )

    payoff_ratio: Decimal | None = None
    payoff_reason: str | None = None
    profit_factor: Decimal | None = None
    profit_factor_reason: str | None = None

    if eligible == 0:
        payoff_reason = "incomplete_evidence" if missing_tuple else "no_terminated_contracts"
        profit_factor_reason = payoff_reason
    elif loss_contracts == 0:
        if missing_tuple:
            payoff_reason = "incomplete_evidence"
            profit_factor_reason = "incomplete_evidence"
        elif win_contracts == 0:
            payoff_reason = "no_winning_or_losing_contracts"
            profit_factor_reason = "no_losing_contracts"
        else:
            payoff_reason = "no_losing_contracts"
            profit_factor_reason = "no_losing_contracts"
    elif win_contracts == 0:
        # All-loss or loss + breakeven: avg_win is undefined -> payoff_ratio is null,
        # while profit_factor = 0 / abs(total_loss) = 0 is mathematically defined.
        payoff_ratio = None
        payoff_reason = "no_winning_contracts"
        profit_factor = Decimal("0.000000000000")
        profit_factor_reason = None
    else:
        assert avg_win is not None and avg_loss is not None and avg_loss > 0
        payoff_ratio = (avg_win / avg_loss).quantize(_RATE_QUANTUM)
        profit_factor = (total_win / (-total_loss)).quantize(_RATE_QUANTUM)

    if missing_tuple:
        status = CohortQualityStatus.INCOMPLETE
    elif eligible == 0:
        status = CohortQualityStatus.NOT_APPLICABLE
    else:
        status = CohortQualityStatus.OBSERVED

    return {
        "winning_contracts": win_contracts,
        "losing_contracts": loss_contracts,
        "breakeven_contracts": be_contracts,
        "eligible_contracts": eligible,
        "excluded_incomplete_contracts": excluded_incomplete_contracts,
        "excluded_exercised_contracts": excluded_exercised_contracts,
        "win_rate": win_rate,
        "avg_win_per_contract": avg_win,
        "avg_loss_per_contract": avg_loss,
        "payoff_ratio": payoff_ratio,
        "payoff_ratio_reason": payoff_reason,
        "expectancy_per_contract": expectancy,
        "profit_factor": profit_factor,
        "profit_factor_reason": profit_factor_reason,
        "max_loss_per_contract": max_loss_per_contract,
        "status": status,
        "missing": missing_tuple,
    }


def _reduce_capital_efficiency(
    facts: Sequence[CohortShareFact],
    *,
    lifecycle: Mapping[str, Any],
    income: Mapping[str, Any],
    cny_ctx: Mapping[str, _ShareCnyFacts],
    scoped_missing: Iterable[str],
) -> dict[str, Any]:
    currencies = sorted({fact.currency for fact in facts})
    scoped_set = set(scoped_missing)
    is_completed = lifecycle["lifecycle_status"] == "completed"

    by_currency: dict[str, dict[str, Any]] = {}
    for ccy in currencies:
        ccy_facts = [fact for fact in facts if fact.currency == ccy]
        by_currency[ccy] = _capital_efficiency_bucket(
            ccy_facts,
            is_completed=is_completed,
            realized_income_cell=income["realized_net_income"]["by_currency"][ccy],
            final_income_cell=(
                income["final_net_income"]["by_currency"][ccy]
                if income["final_net_income"] is not None
                else None
            ),
            capital_days_fn=lambda f: f.capital_days,
            capital_missing_fn=lambda f: f.capital_missing,
            scoped_missing=scoped_set,
        )

    cny_total = _capital_efficiency_bucket(
        facts,
        is_completed=is_completed,
        realized_income_cell=income["realized_net_income"]["cny_total"],
        final_income_cell=(
            income["final_net_income"]["cny_total"]
            if income["final_net_income"] is not None
            else None
        ),
        capital_days_fn=lambda f: _share_cny_capital_days(f, cny_ctx[f.fact_id]),
        capital_missing_fn=lambda f: cny_ctx[f.fact_id].capital_fx_missing,
        scoped_missing=scoped_set,
    )
    return {
        "by_currency": by_currency,
        "cny_total": {"currency": "CNY", **cny_total},
    }


def _share_cny_capital_days(fact: CohortShareFact, cny: _ShareCnyFacts) -> Decimal | None:
    if (
        fact.occupied_capital is None
        or fact.holding_days is None
        or cny.capital_fx_rate is None
        or cny.capital_fx_missing
    ):
        return None
    occ_cny = quantize_money(fact.occupied_capital * cny.capital_fx_rate)
    return (occ_cny * fact.holding_days).quantize(CAPITAL_DAYS_QUANTUM)


def _capital_efficiency_bucket(
    facts: Sequence[CohortShareFact],
    *,
    is_completed: bool,
    realized_income_cell: Mapping[str, Any],
    final_income_cell: Mapping[str, Any] | None,
    capital_days_fn,
    capital_missing_fn,
    scoped_missing: set[str],
) -> dict[str, Any]:
    if not facts:
        return {
            "capital_days": None,
            "realized_capital_days": None,
            "remaining_capital_days": None,
            "cohort_statistic_days": None,
            "average_occupied_capital": None,
            "avg_holding_days": None,
            "realized_statistic_days": None,
            "realized_average_occupied_capital": None,
            "realized_return": None,
            "realized_annualized_return": None,
            "realized_status": CohortQualityStatus.NOT_APPLICABLE,
            "final_statistic_days": None,
            "final_average_occupied_capital": None,
            "final_return": None,
            "final_annualized_return": None,
            "final_status": CohortQualityStatus.NOT_APPLICABLE,
            "status": CohortQualityStatus.NOT_APPLICABLE,
            "missing": (),
        }

    terminated = [f for f in facts if f.state == "terminated"]
    open_shares = [f for f in facts if f.state == "open"]
    unresolved = [f for f in facts if f.state in {"unresolved_after_expiry", "failed"}]

    realized_cap_missing = set(scoped_missing)
    remaining_cap_missing = set(scoped_missing)
    for item in unresolved:
        realized_cap_missing.update(capital_missing_fn(item) or item.lifecycle_missing or ("terminal_evidence_missing",))
        remaining_cap_missing.update(capital_missing_fn(item) or item.lifecycle_missing or ("terminal_evidence_missing",))

    realized_cap_days = Decimal(0)
    for f in terminated:
        m = capital_missing_fn(f)
        realized_cap_missing.update(m)
        cd = capital_days_fn(f)
        if cd is None:
            if not m:
                realized_cap_missing.add("capital_identity_missing")
        else:
            realized_cap_days += cd

    remaining_cap_days = Decimal(0)
    for f in open_shares:
        m = capital_missing_fn(f)
        remaining_cap_missing.update(m)
        cd = capital_days_fn(f)
        if cd is None:
            if not m:
                remaining_cap_missing.add("capital_identity_missing")
        else:
            remaining_cap_days += cd

    total_cap_missing = realized_cap_missing | remaining_cap_missing
    realized_cap_days_out = (
        None if realized_cap_missing else realized_cap_days.quantize(CAPITAL_DAYS_QUANTUM)
    )
    remaining_cap_days_out = (
        None if remaining_cap_missing else remaining_cap_days.quantize(CAPITAL_DAYS_QUANTUM)
    )
    capital_days_out = (
        None
        if total_cap_missing
        else (realized_cap_days + remaining_cap_days).quantize(CAPITAL_DAYS_QUANTUM)
    )

    # Cohort active observation span.
    cohort_statistic_days: Decimal | None = None
    average_occupied_capital: Decimal | None = None
    if capital_days_out is not None and not total_cap_missing:
        min_open = min(f.opened_at_ms for f in facts)
        max_end = max(f.effective_end_at_ms for f in facts if f.effective_end_at_ms is not None)
        span_ms = max(Decimal(max_end - min_open), MILLISECONDS_PER_DAY)
        cohort_statistic_days = (span_ms / MILLISECONDS_PER_DAY).quantize(_DAYS_QUANTUM)
        average_occupied_capital = quantize_money(capital_days_out / cohort_statistic_days)

    # Terminated average holding days (contract-weighted).
    avg_holding_days: Decimal | None = None
    if terminated and not any(f.holding_days is None for f in terminated):
        total_term_contracts = sum(f.contracts for f in terminated)
        if total_term_contracts > 0:
            weighted_days = sum(
                (Decimal(f.contracts) * (f.holding_days or Decimal(0)) for f in terminated),
                Decimal(0),
            )
            avg_holding_days = (weighted_days / Decimal(total_term_contracts)).quantize(_DAYS_QUANTUM)

    # Realized return & annualized return.
    realized_stat_days: Decimal | None = None
    realized_avg_cap: Decimal | None = None
    realized_return: Decimal | None = None
    realized_ann_return: Decimal | None = None
    realized_missing = set(realized_cap_missing)
    if not terminated and not unresolved:
        realized_status = CohortQualityStatus.NOT_APPLICABLE
    else:
        if not realized_cap_missing and realized_cap_days_out is not None:
            if realized_cap_days_out <= 0:
                realized_missing.add("capital_non_positive")
            else:
                r_min_open = min(f.opened_at_ms for f in terminated)
                r_max_end = max(f.terminal_at_ms for f in terminated if f.terminal_at_ms is not None)
                r_span_ms = max(Decimal(r_max_end - r_min_open), MILLISECONDS_PER_DAY)
                realized_stat_days = (r_span_ms / MILLISECONDS_PER_DAY).quantize(_DAYS_QUANTUM)
                realized_avg_cap = quantize_money(realized_cap_days_out / realized_stat_days)
        realized_missing.update(realized_income_cell["missing"])
        if not realized_missing and realized_cap_days_out is not None and realized_stat_days is not None:
            r_inc = realized_income_cell["amount"]
            assert r_inc is not None
            realized_return = (r_inc * realized_stat_days / realized_cap_days_out).quantize(_RATE_QUANTUM)
            realized_ann_return = (r_inc * Decimal(365) / realized_cap_days_out).quantize(_RATE_QUANTUM)
        realized_status = (
            CohortQualityStatus.INCOMPLETE if realized_missing else CohortQualityStatus.OBSERVED
        )

    # Final return & annualized return (only when completed AND evidence complete).
    final_stat_days: Decimal | None = None
    final_avg_cap: Decimal | None = None
    final_return: Decimal | None = None
    final_ann_return: Decimal | None = None
    final_missing: set[str] = set()
    if not is_completed or final_income_cell is None:
        final_status = CohortQualityStatus.NOT_APPLICABLE
    else:
        if not total_cap_missing and capital_days_out is not None and cohort_statistic_days is not None:
            if capital_days_out <= 0:
                final_missing.add("capital_non_positive")
            else:
                final_stat_days = cohort_statistic_days
                final_avg_cap = average_occupied_capital
        final_missing.update(total_cap_missing)
        final_missing.update(final_income_cell["missing"])
        if not final_missing and capital_days_out is not None and final_stat_days is not None:
            f_inc = final_income_cell["amount"]
            assert f_inc is not None
            final_return = (f_inc * final_stat_days / capital_days_out).quantize(_RATE_QUANTUM)
            final_ann_return = (f_inc * Decimal(365) / capital_days_out).quantize(_RATE_QUANTUM)
        final_status = CohortQualityStatus.INCOMPLETE if final_missing else CohortQualityStatus.OBSERVED

    all_missing = tuple(sorted(total_cap_missing | realized_missing | final_missing))
    bucket_status = CohortQualityStatus.INCOMPLETE if all_missing else CohortQualityStatus.OBSERVED
    return {
        "capital_days": capital_days_out,
        "realized_capital_days": realized_cap_days_out,
        "remaining_capital_days": remaining_cap_days_out,
        "cohort_statistic_days": cohort_statistic_days,
        "average_occupied_capital": average_occupied_capital,
        "avg_holding_days": avg_holding_days,
        "realized_statistic_days": realized_stat_days,
        "realized_average_occupied_capital": realized_avg_cap,
        "realized_return": realized_return,
        "realized_annualized_return": realized_ann_return,
        "realized_status": realized_status,
        "final_statistic_days": final_stat_days,
        "final_average_occupied_capital": final_avg_cap,
        "final_return": final_return,
        "final_annualized_return": final_ann_return,
        "final_status": final_status,
        "status": bucket_status,
        "missing": all_missing,
    }


def _dimension_value(fact: CohortShareFact, dim: str) -> str:
    if dim == "account":
        return fact.account
    if dim == "broker":
        return fact.broker
    if dim == "symbol":
        return fact.symbol
    if dim == "currency":
        return fact.currency
    if dim == "leg_type":
        return fact.leg_type
    if dim == "strategy":
        return fact.strategy
    local_open = datetime.fromtimestamp(fact.opened_at_ms / 1000, tz=_REPORTING_TIMEZONE)
    if dim == "opening_month":
        return local_open.strftime("%Y-%m")
    if dim == "opening_year":
        return f"{local_open.year:04d}"
    raise ValueError(f"unsupported group_by dimension: {dim}")


def _build_groups(
    facts: Sequence[CohortShareFact],
    *,
    group_dims: tuple[str, ...],
    cny_ctx: Mapping[str, _ShareCnyFacts],
    scoped_missing: Iterable[str] = (),
) -> tuple[dict[str, Any], ...]:
    if not group_dims:
        return ()
    grouped: dict[tuple[str, ...], list[CohortShareFact]] = defaultdict(list)
    for fact in facts:
        key_tuple = tuple(_dimension_value(fact, dim) for dim in group_dims)
        grouped[key_tuple].append(fact)

    out: list[dict[str, Any]] = []
    base_scoped = tuple(scoped_missing)
    for key_tuple in sorted(grouped):
        member_facts = grouped[key_tuple]
        group_scoped = (
            (*base_scoped, "strategy_attribution_conflict")
            if "strategy" in group_dims
            and any("strategy_attribution_conflict" in f.missing for f in member_facts)
            else base_scoped
        )
        bundle = _aggregate_cohort_bundle(
            member_facts,
            cny_ctx=cny_ctx,
            scoped_missing=group_scoped,
        )
        out.append(
            {
                "key": {dim: val for dim, val in zip(group_dims, key_tuple, strict=True)},
                "lifecycle": bundle["lifecycle"],
                "cohort_cashflow": bundle["cohort_cashflow"],
                "cohort_income": bundle["cohort_income"],
                "trade_quality": bundle["trade_quality"],
                "capital_efficiency": bundle["capital_efficiency"],
                "quality": {
                    "status": bundle["quality_status"],
                    "missing": bundle["quality_missing"],
                },
            }
        )
    return tuple(out)


def _cohort_fact_sort_key(fact: CohortShareFact) -> tuple[Any, ...]:
    return (
        fact.opened_at_ms,
        fact.open_lot_id,
        fact.terminal_at_ms if fact.terminal_at_ms is not None else 2**63,
        fact.fact_id,
    )


__all__ = [
    "COHORT_GROUP_BY_DIMENSIONS",
    "COHORT_LEG_TYPES",
    "COHORT_STRATEGIES",
    "CohortQualityStatus",
    "CohortShareFact",
    "OpeningCohortReduction",
    "reduce_opening_cohort_performance",
]
