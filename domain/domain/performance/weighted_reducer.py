from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from domain.domain.ledger.cash_facts import OptionFeeCashEvent, cash_facts_for_trade_event
from domain.domain.ledger.economics import OptionEconomicAllocation, fee_fact_for_event
from domain.domain.ledger.events import LedgerDiagnostic, TradeEvent, lot_id_for_open_event
from domain.domain.ledger.fees import FeeBasis, FeeFact
from domain.domain.ledger.lots import PositionLot
from domain.domain.ledger.projection import ProjectionResult
from domain.domain.money import quantize_money, to_decimal
from domain.domain.option_position_identity import normalize_broker
from domain.domain.performance.attribution import valid_combo_group_ids
from domain.domain.performance.cash_conversion import validate_observed_cash_conversion
from domain.domain.performance.models import (
    CAPITAL_DAYS_QUANTUM,
    MILLISECONDS_PER_DAY,
    MetricStatus,
)
from domain.domain.performance.period import PeriodWindow
from domain.domain.performance.period_cashflow import reduce_period_option_cashflow
from domain.domain.strategy_membership import (
    OptionStrategyMembership,
    resolve_option_strategy_membership,
    resolve_strategy_metadata,
)


_REPORTING_TIMEZONE = ZoneInfo("Asia/Shanghai")
_RATE_QUANTUM = Decimal("0.000000000001")
_ECONOMIC_FAILURES = {
    "currency_conflict",
    "economic_adjust_invalid",
    "economic_adjust_non_conserving",
}
PERFORMANCE_PARTIAL_PROJECTION_CODES = frozenset({
    "cc_lp_membership_incomplete",
    "combo_membership_incomplete",
    "csp_lc_membership_incomplete",
    "economic_adjust_invalid",
    "economic_adjust_non_conserving",
    "target_economic_units_mismatch",
})
_DIAGNOSTIC_REASONS = {
    "economic_adjust_invalid": "economic_adjust_invalid",
    "economic_adjust_non_conserving": "economic_adjust_non_conserving",
    "combo_membership_incomplete": "strategy_attribution_conflict",
    "csp_lc_membership_incomplete": "strategy_attribution_conflict",
    "cc_lp_membership_incomplete": "strategy_attribution_conflict",
    "target_economic_units_mismatch": "currency_conflict",
}
_EXPIRY_CLOSE_TYPES = {
    "expire_auto_close",
    "expire_close",
    "expiration_close",
    "expiration_zero_close",
    "expired",
}
_STATUS_RANK = {"observed": 0, "estimated": 1, "partial": 2}


class PerformanceScopeError(ValueError):
    pass


@dataclass(frozen=True)
class WeightedOptionFact:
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
    state: str
    strike: Decimal
    multiplier: Decimal
    contracts: int
    opening_option_cash: Decimal
    opening_actual_fee: Decimal | None
    terminal_option_cash: Decimal | None
    terminal_actual_fee: Decimal | None
    option_net_cashflow: Decimal | None
    occupied_capital: Decimal | None
    capital_days: Decimal | None
    win_eligible: bool
    win: bool | None
    status: MetricStatus
    missing: tuple[str, ...] = ()
    cash_missing: tuple[str, ...] = field(default=(), repr=False)
    capital_missing: tuple[str, ...] = field(default=(), repr=False)
    win_missing: tuple[str, ...] = field(default=(), repr=False)

    @property
    def leg_type(self) -> str:
        return self.membership.leg_type

    @property
    def attribution_strategy(self) -> str:
        return self.membership.strategy

    @property
    def strategy_group_id(self) -> str | None:
        return self.membership.strategy_group_id

    @property
    def source_lot_id(self) -> str | None:
        return self.membership.source_lot_id


@dataclass(frozen=True)
class PerformanceReduction:
    period: PeriodWindow
    facts: tuple[WeightedOptionFact, ...]
    bundle: Mapping[str, Any]
    breakdowns: Mapping[str, tuple[Mapping[str, Any], ...]]
    diagnostics: tuple[LedgerDiagnostic, ...]
    cashflow_facts: tuple[Mapping[str, Any], ...] = ()


def reduce_option_performance(
    projection: ProjectionResult,
    *,
    period: PeriodWindow,
    account: str | None = None,
    accounts: Iterable[str] | None = None,
    broker: str | None = None,
    fee_cash_events: Iterable[OptionFeeCashEvent] = (),
    fee_mode: str = "actual",
    basis: str | None = None,
) -> PerformanceReduction:
    """Reduce one projection; omitted basis preserves the offline combined contract."""

    legacy_report, resolved_basis, account_scopes, broker_scope = _resolve_reduction_scope(
        basis=basis,
        account=account,
        accounts=accounts,
        broker=broker,
    )
    period_cashflow, cashflow_facts = reduce_period_option_cashflow(
        projection,
        period=period,
        accounts=account_scopes or None,
        broker=broker_scope,
        fee_cash_events=fee_cash_events,
        fee_mode=fee_mode,
    )
    if resolved_basis == "cashflow":
        return PerformanceReduction(
            period=period,
            facts=(),
            breakdowns={},
            diagnostics=(),
            cashflow_facts=cashflow_facts,
            bundle={
                "period_option_net_cashflow": period_cashflow,
                "status": period_cashflow["status"],
                "missing": period_cashflow["missing"],
            },
        )
    allocations_by_lot: dict[str, list[OptionEconomicAllocation]] = defaultdict(list)
    for allocation in projection.allocations:
        allocations_by_lot[allocation.target_lot_id].append(allocation)
    lots_by_id = {lot.lot_id: lot for lot in projection.lots}
    diagnostics, diagnostic_missing, affected_lot_missing, failed_lot_ids = _collect_scoped_diagnostics(
        projection.diagnostics,
        lots_by_id=lots_by_id,
        period=period,
        basis=resolved_basis,
        accounts=account_scopes,
        broker=broker_scope,
    )
    opens_by_lot = {lot_id_for_open_event(event): event for event in projection.effective_open_events}
    selected_lot_ids = _select_lot_ids(
        lots_by_id,
        allocations_by_lot=allocations_by_lot,
        failed_lot_ids=failed_lot_ids,
        period=period,
        basis=resolved_basis,
        accounts=account_scopes,
        broker=broker_scope,
    )
    if selected_lot_ids - set(opens_by_lot) - failed_lot_ids:
        raise PerformanceScopeError("effective opening facts are incomplete")
    if set(allocations_by_lot) - set(lots_by_id):
        raise PerformanceScopeError("economic allocation targets an unknown lot")
    valid_groups = valid_combo_group_ids(projection.effective_open_events)
    allocation_facts = _build_allocation_facts(
        selected_lot_ids,
        lots_by_id=lots_by_id,
        opens_by_lot=opens_by_lot,
        allocations_by_lot=allocations_by_lot,
        affected_lot_missing=affected_lot_missing,
        failed_lot_ids=failed_lot_ids,
        valid_combo_group_ids=valid_groups,
        period=period,
    )
    ordered_facts = (
        _filter_terminated_facts(
            allocation_facts,
            period=period,
            effective_cash_events=projection.effective_cash_events,
            cashflow_facts=cashflow_facts,
        )
        if resolved_basis == "terminated"
        else allocation_facts
    )
    breakdowns = _breakdowns(ordered_facts, statistic_days=period.statistic_days)
    bundle = _finalize_performance_bundle(
        ordered_facts,
        allocation_facts=allocation_facts,
        breakdowns=breakdowns,
        projection=projection,
        allocations_by_lot=allocations_by_lot,
        period=period,
        basis=resolved_basis,
        accounts=account_scopes,
        broker=broker_scope,
        diagnostic_missing=diagnostic_missing,
        period_cashflow=period_cashflow,
        legacy_report=legacy_report,
    )
    return PerformanceReduction(
        period=period,
        facts=ordered_facts,
        bundle=bundle,
        breakdowns=breakdowns,
        diagnostics=diagnostics,
        cashflow_facts=cashflow_facts,
    )


def _normalize_account_scopes(
    *,
    account: str | None,
    accounts: Iterable[str] | None,
) -> set[str]:
    account_scope = str(account or "").strip().lower()
    normalized: set[str] = set()
    if accounts is not None:
        if isinstance(accounts, (str, bytes)):
            raise ValueError("accounts must contain nonblank account names")
        for item in accounts:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("accounts must contain nonblank account names")
            normalized.add(item.strip().lower())
        if not normalized:
            raise ValueError("accounts must contain nonblank account names")
    return {account_scope} if account_scope else normalized


def _resolve_reduction_scope(
    *,
    basis: str | None,
    account: str | None,
    accounts: Iterable[str] | None,
    broker: str | None,
) -> tuple[bool, str, set[str], str | None]:
    legacy_report = basis is None
    resolved_basis = "opening_cohort" if legacy_report else basis
    if resolved_basis not in {"opening_cohort", "terminated", "cashflow"}:
        raise ValueError("basis must be terminated, opening_cohort, or cashflow")
    account_scopes = _normalize_account_scopes(account=account, accounts=accounts)
    if broker is not None and (not isinstance(broker, str) or not broker.strip()):
        raise ValueError("broker must be nonblank")
    broker_scope = normalize_broker(broker) if broker is not None else None
    return legacy_report, resolved_basis, account_scopes, broker_scope


def _collect_scoped_diagnostics(
    raw_diagnostics: Sequence[LedgerDiagnostic],
    *,
    lots_by_id: Mapping[str, PositionLot],
    period: PeriodWindow,
    basis: str,
    accounts: set[str],
    broker: str | None,
) -> tuple[
    tuple[LedgerDiagnostic, ...],
    tuple[str, ...],
    dict[str, tuple[str, ...]],
    set[str],
]:
    diagnostics: list[LedgerDiagnostic] = []
    diagnostic_reasons: set[str] = set()
    for item in raw_diagnostics:
        if not _diagnostic_in_scope(item, accounts=accounts, broker=broker):
            continue
        if basis != "terminated" and not _diagnostic_in_period(item, lots_by_id=lots_by_id, period=period):
            continue
        if item.severity == "error" and item.code not in PERFORMANCE_PARTIAL_PROJECTION_CODES:
            raise PerformanceScopeError("ledger projection contains an in-scope error")
        diagnostics.append(item)
        reason = _DIAGNOSTIC_REASONS.get(item.code)
        if reason:
            diagnostic_reasons.add(reason)
    scoped_diagnostics = tuple(diagnostics)
    affected_lot_missing = _affected_lot_missing(scoped_diagnostics)
    failed_lot_ids = {
        lot_id
        for lot_id, missing in affected_lot_missing.items()
        if _ECONOMIC_FAILURES.intersection(missing)
    }
    return (
        scoped_diagnostics,
        tuple(sorted(diagnostic_reasons)),
        affected_lot_missing,
        failed_lot_ids,
    )


def _lot_selected_for_terminated_basis(
    lot: PositionLot,
    *,
    allocations: Sequence[OptionEconomicAllocation],
    period: PeriodWindow,
    is_failed: bool,
) -> bool:
    if lot.opened_at_ms >= period.effective_end_exclusive_at_ms:
        return False
    if is_failed or any(period.contains(item.closed_at_ms) for item in allocations):
        return True
    if _expiration_end_ms(lot.contract_key.expiration_ymd) > period.effective_end_exclusive_at_ms:
        return False
    closed_before_end = sum(
        item.contracts
        for item in allocations
        if item.closed_at_ms < period.effective_end_exclusive_at_ms
    )
    return closed_before_end < lot.contracts_opened


def _select_lot_ids(
    lots_by_id: Mapping[str, PositionLot],
    *,
    allocations_by_lot: Mapping[str, Sequence[OptionEconomicAllocation]],
    failed_lot_ids: set[str],
    period: PeriodWindow,
    basis: str,
    accounts: set[str],
    broker: str | None,
) -> set[str]:
    selected: set[str] = set()
    for lot_id, lot in lots_by_id.items():
        if lot.asset_type != "option":
            continue
        if accounts and lot.contract_key.account not in accounts:
            continue
        if broker and lot.contract_key.broker != broker:
            continue
        if basis == "opening_cohort":
            matched = period.contains(lot.opened_at_ms)
        else:
            matched = _lot_selected_for_terminated_basis(
                lot,
                allocations=allocations_by_lot.get(lot_id, ()),
                period=period,
                is_failed=lot_id in failed_lot_ids,
            )
        if matched:
            selected.add(lot_id)
    return selected




def _build_allocation_facts(
    selected_lot_ids: set[str],
    *,
    lots_by_id: Mapping[str, PositionLot],
    opens_by_lot: Mapping[str, TradeEvent],
    allocations_by_lot: Mapping[str, Sequence[OptionEconomicAllocation]],
    affected_lot_missing: Mapping[str, tuple[str, ...]],
    failed_lot_ids: set[str],
    valid_combo_group_ids: set[str],
    period: PeriodWindow,
) -> tuple[WeightedOptionFact, ...]:
    facts: list[WeightedOptionFact] = []
    for lot_id in sorted(selected_lot_ids):
        lot = lots_by_id[lot_id]
        lot_missing = set(affected_lot_missing.get(lot_id, ()))
        if lot_id in failed_lot_ids:
            facts.append(_failed_fact(lot, missing=tuple(sorted(lot_missing))))
            continue
        open_event = opens_by_lot[lot_id]
        membership = resolve_option_strategy_membership(
            lot.contract_key,
            lot.position_side,
            open_event.raw_payload,
            valid_combo_group_ids=valid_combo_group_ids,
            source_id=open_event.event_id,
        )
        lot_missing.update(membership.issues)
        facts.extend(
            _facts_for_lot(
                lot,
                open_event,
                allocations_by_lot.get(lot_id, ()),
                period=period,
                membership=membership,
                lot_missing=tuple(sorted(lot_missing)),
            )
        )
    return tuple(sorted(facts, key=_fact_sort_key))


def _is_terminated_basis_fact(fact: WeightedOptionFact, *, period: PeriodWindow) -> bool:
    return (
        (fact.terminal_at_ms is not None and period.contains(fact.terminal_at_ms))
        or fact.state in {"failed", "unresolved_after_expiry"}
    )


def _is_proved_zero_price_cause_pending(
    fact: WeightedOptionFact,
    *,
    zero_price_terminal_ids: set[str],
) -> bool:
    if (
        fact.state != "terminated"
        or fact.terminal_kind != "cause_pending"
        or fact.terminal_event_id not in zero_price_terminal_ids
        or fact.terminal_option_cash != 0
        or fact.option_net_cashflow is None
    ):
        return False
    return (
        fact.terminal_at_ms is not None
        and fact.terminal_at_ms >= fact.opened_at_ms
        and not fact.cash_missing
        and not fact.capital_missing
        and set(fact.missing) <= {"close_reason_pending"}
    )


def _filter_terminated_facts(
    allocation_facts: Sequence[WeightedOptionFact],
    *,
    period: PeriodWindow,
    effective_cash_events: Sequence[TradeEvent],
    cashflow_facts: Sequence[Mapping[str, Any]],
) -> tuple[WeightedOptionFact, ...]:
    # Missing lifecycle evidence must not become a proved zero or an earned opening credit.
    terminal_cash_missing = {
        cash["source_event_id"]: set(cash["missing"])
        for cash in cashflow_facts
        if cash["fact_kind"] == "option_trade_cash_gross"
    }
    zero_price_terminal_ids = {
        event.event_id
        for event in effective_cash_events
        if event.price == 0
    }
    checked: list[WeightedOptionFact] = []
    for fact in allocation_facts:
        if not _is_terminated_basis_fact(fact, period=period):
            continue
        income_missing = set(fact.win_missing)
        # A proved zero-price economic close can earn income before its reason
        # is classified. Keep the reason gap on win/row quality, not cash.
        if _is_proved_zero_price_cause_pending(fact, zero_price_terminal_ids=zero_price_terminal_ids):
            income_missing.discard("close_reason_pending")
        missing = {*income_missing, *terminal_cash_missing.get(fact.terminal_event_id, ())}
        if missing:
            fact = replace(
                fact,
                option_net_cashflow=None,
                status=MetricStatus.PARTIAL,
                cash_missing=tuple(sorted({*fact.cash_missing, *missing})),
                missing=tuple(sorted({*fact.missing, *missing})),
            )
        checked.append(fact)
    return tuple(sorted(checked, key=_fact_sort_key))


def _merge_cny_and_breakdown_quality(
    bundle: Mapping[str, Any],
    *,
    cny_total: Mapping[str, Any],
    breakdowns: Mapping[str, tuple[Mapping[str, Any], ...]],
) -> dict[str, Any]:
    cny_missing = set(cny_total["missing"])
    partial_breakdown_missing = {
        reason
        for rows in breakdowns.values()
        for row in rows
        if row["status"] == MetricStatus.PARTIAL
        for reason in row["missing"]
    }
    extra_missing = cny_missing | partial_breakdown_missing
    return {
        **bundle,
        "option_net_cashflow": {
            **bundle["option_net_cashflow"],
            "cny_total": cny_total,
        },
        "status": MetricStatus.PARTIAL if extra_missing else bundle["status"],
        "missing": tuple(sorted({*bundle["missing"], *extra_missing})),
    }


def _finalize_performance_bundle(
    ordered_facts: Sequence[WeightedOptionFact],
    *,
    allocation_facts: Sequence[WeightedOptionFact],
    breakdowns: Mapping[str, tuple[Mapping[str, Any], ...]],
    projection: ProjectionResult,
    allocations_by_lot: Mapping[str, Sequence[OptionEconomicAllocation]],
    period: PeriodWindow,
    basis: str,
    accounts: set[str],
    broker: str | None,
    diagnostic_missing: Sequence[str],
    period_cashflow: Mapping[str, Any],
    legacy_report: bool,
) -> dict[str, Any]:
    bundle = _aggregate_bundle(
        ordered_facts,
        statistic_days=period.statistic_days,
        scoped_missing=tuple(
            reason for reason in diagnostic_missing if reason != "strategy_attribution_conflict"
        ),
    )
    cny_total = _cny_cashflow_total(
        ordered_facts,
        events=projection.effective_cash_events,
        allocation_facts=allocation_facts if basis == "terminated" else None,
    )
    bundle = _merge_cny_and_breakdown_quality(
        bundle,
        cny_total=cny_total,
        breakdowns=breakdowns,
    )
    bundle = {
        **bundle,
        "daily_occupied_capital": _daily_occupied_capital(
            projection,
            allocations_by_lot=allocations_by_lot,
            period=period,
            accounts=accounts,
            broker=broker,
        ),
    }
    if legacy_report:
        return {
            **bundle,
            "period_option_net_cashflow": period_cashflow,
            "status": max((bundle["status"], period_cashflow["status"]), key=_STATUS_RANK.__getitem__),
            "missing": tuple(sorted({*bundle["missing"], *period_cashflow["missing"]})),
        }
    return bundle


def _daily_occupied_capital(
    projection: ProjectionResult,
    *,
    allocations_by_lot: Mapping[str, Sequence[OptionEconomicAllocation]],
    period: PeriodWindow,
    accounts: set[str],
    broker: str | None,
) -> dict[str, Any]:
    diagnostics = tuple(
        item for item in projection.diagnostics
        if _diagnostic_in_scope(item, accounts=accounts, broker=broker)
    )
    affected = _affected_lot_missing(diagnostics)
    lot_ids = {lot.lot_id for lot in projection.lots}
    global_missing: set[str] = set()
    for item in diagnostics:
        reason = _DIAGNOSTIC_REASONS.get(item.code)
        if reason not in _ECONOMIC_FAILURES:
            continue
        targets = _affected_lot_missing((item,))
        details = item.details if isinstance(item.details, dict) else {}
        if not targets or set(targets) - lot_ids or details.get("cohort_time_unreliable"):
            global_missing.add(reason)

    capital_days: dict[str, Decimal] = defaultdict(Decimal)
    missing: dict[str, set[str]] = defaultdict(set)
    for lot in projection.lots:
        if (lot.asset_type != "option" or lot.opened_at_ms >= period.effective_end_exclusive_at_ms
                or (accounts and lot.contract_key.account not in accounts)
                or (broker and lot.contract_key.broker != broker)):
            continue
        currency = lot.currency
        capital_days[currency] += Decimal(0)
        missing[currency].update(global_missing)
        admitted = [
            item for item in allocations_by_lot.get(lot.lot_id, ())
            if item.closed_at_ms < period.effective_end_exclusive_at_ms
        ]
        remaining = lot.contracts_opened - sum(item.contracts for item in admitted)
        if remaining < 0:
            missing[currency].add("capital_identity_missing")
            continue
        segments = [
            (item.contracts, item.closed_at_ms,
             "terminal_evidence_conflict" if _terminal_kind(item) == "conflicting" else None)
            for item in admitted
        ]
        if remaining:
            unresolved = _expiration_end_ms(lot.contract_key.expiration_ymd) <= period.effective_end_exclusive_at_ms
            segments.append((remaining, period.effective_end_exclusive_at_ms,
                             "terminal_evidence_missing" if unresolved else None))
        for contracts, ended_at_ms, terminal_missing in segments:
            if ended_at_ms < lot.opened_at_ms:
                missing[currency].add("capital_identity_missing")
                continue
            start = max(lot.opened_at_ms, period.effective_start_at_ms)
            end = min(ended_at_ms, period.effective_end_exclusive_at_ms)
            if end <= start:
                continue
            missing[currency].update(set(affected.get(lot.lot_id, ())) & _ECONOMIC_FAILURES)
            if terminal_missing:
                missing[currency].add(terminal_missing)
            # Reuse the canonical principal; actual daily duration has no one-day floor.
            occupied, _return_days, capital_missing = _capital(
                lot, contracts=contracts, opened_at_ms=start, end_at_ms=end, unresolved_reason=None,
            )
            missing[currency].update(capital_missing)
            if occupied is not None and not capital_missing:
                capital_days[currency] += occupied * Decimal(end - start) / MILLISECONDS_PER_DAY
    return {
        "by_currency": {
            currency: {
                "amount": None if missing[currency] else quantize_money(days / period.statistic_days),
                "status": MetricStatus.PARTIAL if missing[currency] else MetricStatus.OBSERVED,
                "missing": tuple(sorted(missing[currency])),
            }
            for currency, days in sorted(capital_days.items())
        },
    }


def _diagnostic_in_scope(
    diagnostic: LedgerDiagnostic,
    *,
    accounts: set[str],
    broker: str | None,
) -> bool:
    if accounts and diagnostic.account and diagnostic.account not in accounts:
        return False
    if broker and diagnostic.broker and normalize_broker(diagnostic.broker) != broker:
        return False
    return True


def _diagnostic_in_period(
    diagnostic: LedgerDiagnostic,
    *,
    lots_by_id: Mapping[str, PositionLot],
    period: PeriodWindow,
) -> bool:
    details = diagnostic.details if isinstance(diagnostic.details, dict) else {}
    if details.get("cohort_time_unreliable") is True:
        return True
    lot_ids = [str(details.get("target_lot_id") or "").strip()]
    raw_many = details.get("target_lot_ids")
    if isinstance(raw_many, (list, tuple)):
        lot_ids.extend(str(item or "").strip() for item in raw_many)
    lot_ids = [item for item in lot_ids if item]
    if not lot_ids or any(item not in lots_by_id for item in lot_ids):
        return True
    return any(period.contains(lots_by_id[item].opened_at_ms) for item in lot_ids)


def _affected_lot_missing(
    diagnostics: Sequence[LedgerDiagnostic],
) -> dict[str, tuple[str, ...]]:
    affected: dict[str, set[str]] = defaultdict(set)
    for item in diagnostics:
        reason = _DIAGNOSTIC_REASONS.get(item.code)
        if not reason:
            continue
        details = item.details if isinstance(item.details, dict) else {}
        lot_ids = [details.get("target_lot_id")]
        raw_many = details.get("target_lot_ids")
        if isinstance(raw_many, (list, tuple)):
            lot_ids.extend(raw_many)
        for value in lot_ids:
            lot_id = str(value or "").strip()
            if lot_id:
                affected[lot_id].add(reason)
    return {key: tuple(sorted(value)) for key, value in affected.items()}


def _facts_for_lot(
    lot: PositionLot,
    open_event: TradeEvent,
    allocations: Iterable[OptionEconomicAllocation],
    *,
    period: PeriodWindow,
    membership: OptionStrategyMembership,
    lot_missing: tuple[str, ...],
) -> list[WeightedOptionFact]:
    admitted = sorted(
        (item for item in allocations if item.closed_at_ms < period.effective_end_exclusive_at_ms),
        key=lambda item: (item.closed_at_ms, item.allocation_id),
    )
    allocated_contracts = sum(item.contracts for item in admitted)
    remaining = lot.contracts_opened - allocated_contracts
    if remaining < 0:
        raise PerformanceScopeError("allocation contracts exceed the opening lot")

    facts = [
        _terminated_fact(
            lot,
            allocation,
            period=period,
            membership=membership,
            lot_missing=lot_missing,
        )
        for allocation in admitted
    ]
    if remaining:
        facts.append(
            _residual_fact(
                lot,
                open_event,
                admitted,
                remaining=remaining,
                period=period,
                membership=membership,
                lot_missing=lot_missing,
            )
        )
    return facts


def _failed_fact(
    lot: PositionLot,
    *,
    missing: tuple[str, ...],
) -> WeightedOptionFact:
    membership = resolve_option_strategy_membership(lot.contract_key, lot.position_side, None)
    return WeightedOptionFact(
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
        opening_option_cash=_opening_cash(lot, lot.contracts_opened),
        opening_actual_fee=None,
        terminal_option_cash=None,
        terminal_actual_fee=None,
        option_net_cashflow=None,
        occupied_capital=None,
        capital_days=None,
        win_eligible=False,
        win=None,
        status=MetricStatus.PARTIAL,
        missing=missing,
        cash_missing=missing,
        capital_missing=missing,
        win_missing=missing,
    )


def _terminated_fact(
    lot: PositionLot,
    allocation: OptionEconomicAllocation,
    *,
    period: PeriodWindow,
    membership: OptionStrategyMembership,
    lot_missing: tuple[str, ...],
) -> WeightedOptionFact:
    terminal_kind = _terminal_kind(allocation)
    unresolved = (
        terminal_kind == "conflicting"
        and _expiration_end_ms(lot.contract_key.expiration_ymd) <= period.effective_end_exclusive_at_ms
    )
    cash_missing = {
        *_fee_missing(allocation.allocated_open_fee),
        *_fee_missing(allocation.close_fee, exercise=terminal_kind == "exercise"),
    }
    net_cash = None
    if not cash_missing:
        assert allocation.allocated_open_fee.amount is not None
        assert allocation.close_fee.amount is not None
        net_cash = quantize_money(
            allocation.open_amount_gross
            + allocation.close_amount_gross
            - allocation.allocated_open_fee.amount
            - allocation.close_fee.amount
        )
    win_eligible, win, win_missing = _terminal_win(
        membership.leg_type,
        terminal_kind=terminal_kind,
        net_cash=net_cash,
        cash_missing=cash_missing,
    )
    occupied_capital, capital_days, capital_missing = _capital(
        lot,
        contracts=allocation.contracts,
        opened_at_ms=lot.opened_at_ms,
        end_at_ms=allocation.closed_at_ms,
        unresolved_reason=("terminal_evidence_conflict" if unresolved else None),
    )
    missing = tuple(sorted({*lot_missing, *cash_missing, *capital_missing, *win_missing}))
    return WeightedOptionFact(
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
        state="unresolved_after_expiry" if unresolved else "terminated",
        strike=to_decimal(lot.contract_key.strike, field_name="strike"),
        multiplier=to_decimal(lot.multiplier, field_name="multiplier"),
        contracts=allocation.contracts,
        opening_option_cash=allocation.open_amount_gross,
        opening_actual_fee=_actual_fee(allocation.allocated_open_fee),
        terminal_option_cash=allocation.close_amount_gross,
        terminal_actual_fee=_actual_fee(allocation.close_fee),
        option_net_cashflow=net_cash,
        occupied_capital=occupied_capital,
        capital_days=capital_days,
        win_eligible=win_eligible,
        win=win,
        status=MetricStatus.PARTIAL if missing else MetricStatus.OBSERVED,
        missing=missing,
        cash_missing=tuple(sorted(cash_missing)),
        capital_missing=tuple(sorted(capital_missing)),
        win_missing=tuple(sorted(win_missing)),
    )


def _residual_fact(
    lot: PositionLot,
    open_event: TradeEvent,
    admitted: Sequence[OptionEconomicAllocation],
    *,
    remaining: int,
    period: PeriodWindow,
    membership: OptionStrategyMembership,
    lot_missing: tuple[str, ...],
) -> WeightedOptionFact:
    total_open_cash = _opening_cash(lot, lot.contracts_opened)
    opening_cash = quantize_money(total_open_cash - sum((item.open_amount_gross for item in admitted), Decimal(0)))
    total_open_fee = fee_fact_for_event(open_event)
    cash_missing = set(_fee_missing(total_open_fee))
    opening_actual_fee = None
    net_cash = None
    if not cash_missing:
        assert total_open_fee.amount is not None
        allocated = sum(
            (item.allocated_open_fee.amount or Decimal(0) for item in admitted),
            Decimal(0),
        )
        opening_actual_fee = quantize_money(total_open_fee.amount - allocated)
        if opening_actual_fee < 0:
            raise PerformanceScopeError("opening fee allocations do not conserve")
        net_cash = quantize_money(opening_cash - opening_actual_fee)

    capital_end = _expiration_end_ms(lot.contract_key.expiration_ymd)
    unresolved = capital_end <= period.effective_end_exclusive_at_ms
    state = "unresolved_after_expiry" if unresolved else "open"
    occupied_capital, capital_days, capital_missing = _capital(
        lot,
        contracts=remaining,
        opened_at_ms=lot.opened_at_ms,
        end_at_ms=capital_end,
        unresolved_reason=("terminal_evidence_missing" if unresolved else None),
    )
    win_missing = {"terminal_evidence_missing"} if unresolved else set()
    split_missing = {"terminal_evidence_missing"} if unresolved else set()
    missing = tuple(
        sorted(
            {
                *lot_missing,
                *cash_missing,
                *capital_missing,
                *win_missing,
                *split_missing,
            }
        )
    )
    return WeightedOptionFact(
        fact_id=f"residual:{lot.lot_id}:{period.effective_end_exclusive_at_ms}",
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
        opening_option_cash=opening_cash,
        opening_actual_fee=opening_actual_fee,
        terminal_option_cash=None,
        terminal_actual_fee=None,
        option_net_cashflow=net_cash,
        occupied_capital=occupied_capital,
        capital_days=capital_days,
        win_eligible=False,
        win=None,
        status=MetricStatus.PARTIAL if missing else MetricStatus.OBSERVED,
        missing=missing,
        cash_missing=tuple(sorted(cash_missing)),
        capital_missing=tuple(sorted(capital_missing)),
        win_missing=tuple(sorted(win_missing)),
    )


def _opening_cash(lot: PositionLot, contracts: int) -> Decimal:
    amount = quantize_money(
        to_decimal(lot.premium_open, field_name="premium")
        * to_decimal(lot.multiplier, field_name="multiplier")
        * Decimal(contracts)
    )
    return amount if lot.position_side == "short" else -amount


def _actual_fee(fee: FeeFact) -> Decimal | None:
    return fee.amount if fee.basis == FeeBasis.ACTUAL else None


def _fee_missing(fee: FeeFact, *, exercise: bool = False) -> tuple[str, ...]:
    if fee.basis == FeeBasis.ACTUAL:
        return ()
    if fee.basis == FeeBasis.ESTIMATED:
        return ("fee_estimated",)
    return (("exercise_fee_missing" if exercise else "fee_missing"),)


def _terminal_kind(allocation: OptionEconomicAllocation) -> str:
    raw = str(allocation.close_type or "").strip().lower()
    if raw == "cause_pending":
        return "cause_pending"
    if raw in _EXPIRY_CLOSE_TYPES:
        return "expiry"
    if raw in {"assignment", "exercise", "buy_to_close", "sell_to_close"}:
        return raw
    if raw == "close":
        return "buy_to_close" if allocation.position_side == "short" else "sell_to_close"
    return "conflicting"


def _terminal_win(
    leg_type: str,
    *,
    terminal_kind: str,
    net_cash: Decimal | None,
    cash_missing: set[str],
) -> tuple[bool, bool | None, set[str]]:
    if terminal_kind == "cause_pending":
        return False, None, {"close_reason_pending"}
    if leg_type.startswith("sell_"):
        if terminal_kind == "expiry":
            return True, True, set()
        if terminal_kind == "assignment":
            return True, False, set()
        if terminal_kind == "buy_to_close":
            if net_cash is None:
                return False, None, set(cash_missing)
            return True, net_cash > 0, set()
        return False, None, {"terminal_evidence_conflict"}
    if terminal_kind == "expiry":
        return True, False, set()
    if terminal_kind == "sell_to_close":
        if net_cash is None:
            return False, None, set(cash_missing)
        return True, net_cash > 0, set()
    if terminal_kind == "exercise":
        return False, None, set()
    return False, None, {"terminal_evidence_conflict"}


def _capital(
    lot: PositionLot,
    *,
    contracts: int,
    opened_at_ms: int,
    end_at_ms: int,
    unresolved_reason: str | None,
) -> tuple[Decimal | None, Decimal | None, set[str]]:
    if contracts <= 0 or end_at_ms < opened_at_ms:
        return None, None, {"capital_identity_missing"}
    multiplier = to_decimal(lot.multiplier, field_name="multiplier")
    if lot.position_side == "short":
        basis = to_decimal(lot.contract_key.strike, field_name="strike") * multiplier
    else:
        basis = to_decimal(lot.premium_open, field_name="premium") * multiplier
    occupied = quantize_money(basis * Decimal(contracts))
    if occupied <= 0:
        return occupied, None, {"capital_non_positive"}
    if unresolved_reason:
        return occupied, None, {unresolved_reason}
    # Each disjoint contract share has a one-day minimum; longer holds keep fractional days.
    duration_ms = max(Decimal(end_at_ms - opened_at_ms), MILLISECONDS_PER_DAY)
    capital_days = (occupied * duration_ms / MILLISECONDS_PER_DAY).quantize(CAPITAL_DAYS_QUANTUM)
    return occupied, capital_days, set()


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


def _aggregate_bundle(
    facts: Sequence[WeightedOptionFact],
    *,
    statistic_days: Decimal,
    scoped_missing: Iterable[str] = (),
) -> dict[str, Any]:
    currencies = sorted({fact.currency for fact in facts})
    cashflow = {"by_currency": {currency: _cashflow_for_currency(facts, currency=currency) for currency in currencies}}
    short_win = _win_rate(facts, side="sell")
    long_win = _win_rate(facts, side="buy")
    short_cash_dist = _cash_distribution(facts, side="sell")
    long_cash_dist = _cash_distribution(facts, side="buy")
    returns = {
        "by_currency": {
            currency: _return_for_currency(
                facts,
                currency=currency,
                statistic_days=statistic_days,
                total_cash=cashflow["by_currency"][currency]["total"],
            )
            for currency in currencies
        }
    }
    child_missing = {
        *scoped_missing,
        *short_win["missing"],
        *long_win["missing"],
    }
    for components in cashflow["by_currency"].values():
        child_missing.update(reason for component in components.values() for reason in component["missing"])
    for item in returns["by_currency"].values():
        child_missing.update(item["missing"])
    partial = (
        bool(child_missing)
        or any(
            component["status"] == MetricStatus.PARTIAL
            for components in cashflow["by_currency"].values()
            for component in components.values()
        )
        or short_win["status"] == MetricStatus.PARTIAL
        or long_win["status"] == MetricStatus.PARTIAL
        or any(item["status"] == MetricStatus.PARTIAL for item in returns["by_currency"].values())
    )
    return {
        "option_net_cashflow": cashflow,
        "sell_option_win_rate": short_win,
        "buy_option_win_rate": long_win,
        "sell_option_cash_distribution": short_cash_dist,
        "buy_option_cash_distribution": long_cash_dist,
        "option_return": returns,
        "status": MetricStatus.PARTIAL if partial else MetricStatus.OBSERVED,
        "missing": tuple(sorted(child_missing)),
    }


def _cashflow_for_currency(
    facts: Sequence[WeightedOptionFact],
    *,
    currency: str,
) -> dict[str, Any]:
    selected = [fact for fact in facts if fact.currency == currency]
    unresolved = [fact for fact in selected if fact.state == "unresolved_after_expiry"]
    return {
        "total": _cash_component(selected),
        "open": _cash_component(
            [fact for fact in selected if fact.state == "open"],
            split_unknown=unresolved,
        ),
        "terminated": _cash_component(
            [fact for fact in selected if fact.state == "terminated"],
            split_unknown=unresolved,
        ),
    }


def _cny_cashflow_total(
    facts: Sequence[WeightedOptionFact],
    *,
    events: Sequence[TradeEvent],
    allocation_facts: Sequence[WeightedOptionFact] | None = None,
) -> dict[str, Any]:
    missing = {reason for fact in facts for reason in fact.cash_missing}
    events_by_id = {event.event_id: event for event in events}
    amount = Decimal(0)
    components_by_event: dict[tuple[str, str], list[tuple[str, Decimal]]] = defaultdict(list)
    selected_ids = {fact.fact_id for fact in facts}
    for fact in allocation_facts if allocation_facts is not None else facts:
        if fact.state == "failed":
            continue
        components = (
            (fact.open_event_id, "option_trade_cash_gross", fact.opening_option_cash),
            (
                fact.open_event_id,
                "option_fee_cash",
                -fact.opening_actual_fee if fact.opening_actual_fee is not None else None,
            ),
            (fact.terminal_event_id, "option_trade_cash_gross", fact.terminal_option_cash),
            (
                fact.terminal_event_id,
                "option_fee_cash",
                -fact.terminal_actual_fee if fact.terminal_actual_fee is not None else None,
            ),
        )
        for event_id, fact_kind, native_amount in components:
            if not event_id or native_amount is None:
                continue
            weight = (Decimal(fact.contracts) if event_id == fact.open_event_id
                      and fact_kind == "option_trade_cash_gross" else native_amount)
            components_by_event[event_id, fact_kind].append((fact.fact_id, weight))
    for (event_id, fact_kind), parts in sorted(components_by_event.items()):
        if not any(fact_id in selected_ids for fact_id, _ in parts):
            continue
        amount_cny, issue = _validated_cny_amount(
            events_by_id.get(event_id),
            fact_kind=fact_kind,
        )
        if amount_cny is None:
            missing.add(issue or "cash_conversion_missing")
            continue
        if allocation_facts is None:
            amount = quantize_money(amount + amount_cny)
            continue
        event = events_by_id[event_id]
        native_total = (Decimal(event.contracts) if event.event_type == "open" and fact_kind == "option_trade_cash_gross"
                        else next(item.amount for item in cash_facts_for_trade_event(event) if item.fact_kind == fact_kind))
        # Cumulative rounding conserves the persisted event conversion across partial closes.
        cumulative = previous_cny = Decimal(0)
        for fact_id, native_amount in parts:
            cumulative += native_amount
            cumulative_cny = quantize_money(amount_cny * cumulative / native_total) if native_total else Decimal(0)
            if fact_id in selected_ids:
                amount += cumulative_cny - previous_cny
            previous_cny = cumulative_cny
    return {
        "currency": "CNY",
        "amount": None if missing else amount,
        "status": MetricStatus.PARTIAL if missing else MetricStatus.OBSERVED,
        "missing": tuple(sorted(missing)),
    }


def _validated_cny_amount(
    event: TradeEvent | None,
    *,
    fact_kind: str,
) -> tuple[Decimal | None, str | None]:
    if event is None:
        return None, "cash_conversion_event_missing"
    cash_fact = next(
        (
            item
            for item in cash_facts_for_trade_event(event)
            if item.fact_kind == fact_kind
        ),
        None,
    )
    if cash_fact is None or cash_fact.amount is None or not cash_fact.currency:
        return None, "option_cash_missing"
    conversion = cash_fact.cash_conversion
    if not isinstance(conversion, Mapping):
        return None, "cash_conversion_missing"
    status = str(conversion.get("status") or "").strip().lower()
    if status != "observed":
        state = "pending" if status == "pending" else "invalid"
        return None, f"cash_conversion_{state}"
    amount_cny, issue = validate_observed_cash_conversion(
        conversion,
        cash_fact_id=cash_fact.fact_id,
        native_amount=cash_fact.amount,
        native_currency=cash_fact.currency,
        effective_at_ms=cash_fact.effective_at_ms,
    )
    if amount_cny is None or issue is not None:
        return None, f"cash_conversion_corrupt:{issue or 'unknown'}"
    return amount_cny, None


def _cash_component(
    facts: Sequence[WeightedOptionFact],
    *,
    split_unknown: Sequence[WeightedOptionFact] = (),
) -> dict[str, Any]:
    missing = {
        *(reason for fact in facts for reason in fact.cash_missing),
        *(reason for fact in split_unknown for reason in fact.cash_missing),
    }
    if split_unknown:
        missing.update(
            reason
            for fact in split_unknown
            for reason in fact.missing
            if reason in {"terminal_evidence_conflict", "terminal_evidence_missing"}
        )
    amount = None
    if not missing:
        amount = quantize_money(sum((fact.option_net_cashflow or Decimal(0) for fact in facts), Decimal(0)))
    return {
        "amount": amount,
        "status": MetricStatus.PARTIAL if missing else MetricStatus.OBSERVED,
        "missing": tuple(sorted(missing)),
    }


def _win_rate(
    facts: Sequence[WeightedOptionFact],
    *,
    side: str,
) -> dict[str, Any]:
    selected = [fact for fact in facts if fact.leg_type.startswith(f"{side}_")]
    missing = {reason for fact in selected for reason in fact.win_missing}
    eligible = sum(fact.contracts for fact in selected if fact.win_eligible)
    winning = sum(fact.contracts for fact in selected if fact.win_eligible and fact.win)
    if missing:
        status = MetricStatus.PARTIAL
        rate = None
    elif eligible == 0:
        status = MetricStatus.NOT_APPLICABLE
        rate = None
    else:
        status = MetricStatus.OBSERVED
        rate = (Decimal(winning) / Decimal(eligible)).quantize(_RATE_QUANTUM)
    return {
        "winning_contracts": winning,
        "eligible_contracts": eligible,
        "rate": rate,
        "status": status,
        "missing": tuple(sorted(missing)),
    }


_CASH_DISTRIBUTION_DISCLAIMER = "以上为期权现金盈亏分布，不含指派后正股持有损益"


def _cash_distribution(
    facts: Sequence[WeightedOptionFact],
    *,
    side: str,
) -> dict[str, Any]:
    """Independent terminated option cash PnL distribution, decoupled from lifecycle ``win``.

    Aggregates split-lot closes by ``WeightedOptionFact.open_lot_id``, classifies strictly by
    net option cash sign (so an assigned Short Put with positive net option cashflow counts as
    a cash-positive option lot), excludes open shares, and marks ``partial`` (never confirming
    zero losses) whenever any cash/fee evidence is missing.
    """

    selected = [fact for fact in facts if fact.leg_type.startswith(f"{side}_")]
    currencies = sorted({fact.currency for fact in selected})
    by_currency: dict[str, dict[str, Any]] = {}
    all_missing: set[str] = set()

    for currency in currencies:
        ccy_facts = [fact for fact in selected if fact.currency == currency]
        distribution = _cash_distribution_for_currency(ccy_facts)
        all_missing.update(distribution["missing"])
        by_currency[currency] = distribution

    if all_missing:
        overall_status = MetricStatus.PARTIAL
    elif not by_currency or all(item["status"] == MetricStatus.NOT_APPLICABLE for item in by_currency.values()):
        overall_status = MetricStatus.NOT_APPLICABLE
    else:
        overall_status = MetricStatus.OBSERVED

    return {
        "by_currency": by_currency,
        "disclaimer": _CASH_DISTRIBUTION_DISCLAIMER,
        "status": overall_status,
        "missing": tuple(sorted(all_missing)),
    }


def _cash_distribution_for_currency(facts: Sequence[WeightedOptionFact]) -> dict[str, Any]:
    """Classify complete terminated lots and propagate this currency's cash evidence."""
    excluded_open = sum(fact.contracts for fact in facts if fact.state != "terminated")
    terminated = [fact for fact in facts if fact.state == "terminated"]
    ccy_missing: set[str] = set()
    lots: dict[str, list[WeightedOptionFact]] = {}
    for fact in terminated:
        lots.setdefault(fact.open_lot_id, []).append(fact)
        if fact.cash_missing:
            ccy_missing.update(fact.cash_missing)
        elif fact.option_net_cashflow is None:
            ccy_missing.add("option_net_cashflow_missing")

    win_lots = 0
    loss_lots = 0
    be_lots = 0
    win_contracts = 0
    loss_contracts = 0
    be_contracts = 0
    win_cash = Decimal("0")
    loss_cash = Decimal("0")  # stored as negative sum
    total_cash = Decimal("0")
    max_single_loss: Decimal | None = None
    complete_lot_count = 0

    for lot_cash, lot_contracts in _complete_cash_lot_totals(lots):
        complete_lot_count += 1
        total_cash += lot_cash
        if lot_cash > 0:
            win_lots += 1
            win_contracts += lot_contracts
            win_cash += lot_cash
        elif lot_cash < 0:
            loss_lots += 1
            loss_contracts += lot_contracts
            loss_cash += lot_cash
            if max_single_loss is None or lot_cash < max_single_loss:
                max_single_loss = lot_cash
        else:
            be_lots += 1
            be_contracts += lot_contracts

    contract_metrics = _cash_contract_metrics(
        win_cash=win_cash,
        loss_cash=loss_cash,
        total_cash=total_cash,
        win_contracts=win_contracts,
        loss_contracts=loss_contracts,
        be_contracts=be_contracts,
    )
    if ccy_missing:
        status = MetricStatus.PARTIAL
        zero_losses_confirmed = False
    elif complete_lot_count == 0:
        status = MetricStatus.NOT_APPLICABLE
        zero_losses_confirmed = False
    else:
        status = MetricStatus.OBSERVED
        zero_losses_confirmed = loss_lots == 0

    return {
        "lot_count": complete_lot_count,
        "winning_lots": win_lots,
        "losing_lots": loss_lots,
        "breakeven_lots": be_lots,
        "winning_contracts": win_contracts,
        "losing_contracts": loss_contracts,
        "breakeven_contracts": be_contracts,
        "excluded_open_contracts": excluded_open,
        **contract_metrics,
        "max_single_loss": quantize_money(max_single_loss) if max_single_loss is not None else None,
        "zero_losses_confirmed": zero_losses_confirmed,
        "disclaimer": _CASH_DISTRIBUTION_DISCLAIMER,
        "status": status,
        "missing": tuple(sorted(ccy_missing)),
    }


def _complete_cash_lot_totals(
    lots: Mapping[str, Sequence[WeightedOptionFact]],
) -> Iterable[tuple[Decimal, int]]:
    """Yield whole-lot cash and contracts in lot order, excluding any incomplete lot."""
    for _lot_id, slices in sorted(lots.items()):
        if any(s.cash_missing or s.option_net_cashflow is None for s in slices):
            continue
        lot_cash = sum((s.option_net_cashflow for s in slices if s.option_net_cashflow is not None), Decimal("0"))
        lot_contracts = sum(s.contracts for s in slices)
        yield lot_cash, lot_contracts


def _cash_contract_metrics(
    *,
    win_cash: Decimal,
    loss_cash: Decimal,
    total_cash: Decimal,
    win_contracts: int,
    loss_contracts: int,
    be_contracts: int,
) -> dict[str, Any]:
    """Use contract denominators and round cash means before calculating the payoff ratio."""
    total_contracts = win_contracts + loss_contracts + be_contracts
    avg_win = (
        quantize_money(win_cash / Decimal(win_contracts))
        if win_contracts > 0
        else None
    )
    avg_loss = (
        quantize_money((-loss_cash) / Decimal(loss_contracts))
        if loss_contracts > 0
        else None
    )
    payoff_ratio = (
        (avg_win / avg_loss).quantize(_RATE_QUANTUM)
        if avg_win is not None and avg_loss is not None and avg_loss > 0
        else None
    )
    expectancy = (
        quantize_money(total_cash / Decimal(total_contracts))
        if total_contracts > 0
        else None
    )
    return {
        "avg_win_per_contract": avg_win,
        "avg_loss_per_contract": avg_loss,
        "payoff_ratio": payoff_ratio,
        "expectancy_per_contract": expectancy,
    }


def _return_for_currency(
    facts: Sequence[WeightedOptionFact],
    *,
    currency: str,
    statistic_days: Decimal,
    total_cash: Mapping[str, Any],
) -> dict[str, Any]:
    selected = [fact for fact in facts if fact.currency == currency]
    missing = {
        *(reason for fact in selected for reason in fact.capital_missing),
        *total_cash["missing"],
    }
    capital_days = None
    average = None
    rate = None
    annualized = None
    if not missing:
        capital_days = sum((fact.capital_days or Decimal(0) for fact in selected), Decimal(0)).quantize(
            CAPITAL_DAYS_QUANTUM
        )
        cash = total_cash["amount"]
        assert cash is not None
        if capital_days <= 0:
            missing.add("capital_non_positive")
        else:
            average = quantize_money(capital_days / statistic_days)
            rate = (cash * statistic_days / capital_days).quantize(_RATE_QUANTUM)
            annualized = (cash * Decimal(365) / capital_days).quantize(_RATE_QUANTUM)
    status = MetricStatus.PARTIAL if missing else MetricStatus.OBSERVED
    return {
        "capital_days": capital_days,
        "average_occupied_capital": average,
        "rate": rate,
        "annualized_rate": annualized,
        "status": status,
        "missing": tuple(sorted(missing)),
    }


def _breakdowns(
    facts: Sequence[WeightedOptionFact],
    *,
    statistic_days: Decimal,
) -> dict[str, tuple[Mapping[str, Any], ...]]:
    local_open = lambda fact: datetime.fromtimestamp(
        fact.opened_at_ms / 1000,
        tz=_REPORTING_TIMEZONE,
    )
    dimensions: tuple[tuple[str, Callable[[WeightedOptionFact], str | None]], ...] = (
        ("opening_years", lambda fact: f"{local_open(fact).year:04d}"),
        ("opening_months", lambda fact: local_open(fact).strftime("%Y-%m")),
        ("accounts", lambda fact: fact.account),
        ("currencies", lambda fact: fact.currency),
        ("leg_types", lambda fact: fact.leg_type),
        ("attribution_strategies", lambda fact: fact.attribution_strategy),
        (
            "parent_universes",
            lambda fact: fact.membership.parent_universe,
        ),
        ("symbols", lambda fact: fact.symbol),
    )
    result: dict[str, tuple[Mapping[str, Any], ...]] = {}
    for name, key_fn in dimensions:
        grouped: dict[str, list[WeightedOptionFact]] = defaultdict(list)
        for fact in facts:
            key = key_fn(fact)
            if key is not None:
                grouped[key].append(fact)
        result[name] = tuple(
            {
                "key": key,
                **_aggregate_bundle(
                    grouped[key],
                    statistic_days=statistic_days,
                    scoped_missing=(
                        ("strategy_attribution_conflict",)
                        if name == "attribution_strategies"
                        and any("strategy_attribution_conflict" in fact.missing for fact in grouped[key])
                        else ()
                    ),
                ),
            }
            for key in sorted(grouped)
        )
    return result


def _fact_sort_key(fact: WeightedOptionFact) -> tuple[Any, ...]:
    return (
        fact.opened_at_ms,
        fact.open_lot_id,
        fact.terminal_at_ms if fact.terminal_at_ms is not None else 2**63,
        fact.fact_id,
    )


__all__ = [
    "PERFORMANCE_PARTIAL_PROJECTION_CODES",
    "PerformanceReduction",
    "PerformanceScopeError",
    "WeightedOptionFact",
    "reduce_option_performance",
]
