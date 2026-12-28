from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from domain.domain.option_position_identity import normalize_broker
from domain.domain.performance.opening_cohort import (
    CohortShareFact,
    OpeningCohortReduction,
    reduce_opening_cohort_performance,
)
from domain.domain.performance.period import (
    OpeningCohortOpeningRange,
    OpeningCohortWindow,
    PeriodWindow,
    REPORTING_TIMEZONE,
    resolve_opening_cohort_observation_window,
)
from domain.domain.performance.weighted_reducer import (
    PERFORMANCE_PARTIAL_PROJECTION_CODES,
    PerformanceReduction,
    PerformanceScopeError,
    WeightedOptionFact,
    reduce_option_performance,
)
from src.application.ledger import api as ledger_api


REPORT_SCHEMA_VERSION = "option_performance.report.v4"
REPORT_V5_SCHEMA_VERSION = "option_performance.report.v5"
METRIC_SEMANTICS = {
    "period_option_net_cashflow": "cash_event_effective_time",
    "option_net_cashflow": "opening_cohort",
    "rows": "opening_cohort",
    "breakdowns": "opening_cohort",
    "option_return": {"selection": "opening_cohort", "numerator": "option_net_cashflow"},
    "sell_option_win_rate": "opening_cohort",
    "buy_option_win_rate": "opening_cohort",
    "sell_option_cash_distribution": "terminated_option_cash_only_excl_assigned_stock",
    "buy_option_cash_distribution": "terminated_option_cash_only_excl_assigned_stock",
    "daily_occupied_capital": "period_overlap_including_carry_in",
}


_CONTROL_GRAPH_CODES = {
    "target_event_ambiguous",
    "target_event_contract_mismatch",
    "target_event_time_invalid",
    "target_event_not_found",
    "target_event_self_reference",
    "target_event_type_invalid",
}


class OptionPerformanceReadError(RuntimeError):
    def __init__(self, *reason_codes: str) -> None:
        self.reason_codes = tuple(sorted(set(reason_codes)))
        super().__init__("option performance ledger input is unavailable")


def build_option_period_performance(
    repo: Any,
    *,
    period: PeriodWindow | OpeningCohortOpeningRange | OpeningCohortWindow,
    config_key: str,
    configured_accounts: Iterable[str],
    account: str | None = None,
    broker: str | None = None,
    include_rows: bool = False,
    basis: str = "terminated",
    contract_version: str = "v4",
    symbol: str | None = None,
    leg_type: str | None = None,
    strategy: str | None = None,
    group_by: Iterable[str] | None = None,
    evidence_file: Any = None,
    eval_view: str = "overview",
    eval_strategy: str | None = None,
    eval_symbol: str | None = None,
    evaluation_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    authority_accounts = tuple(
        sorted(
            {
                str(item or "").strip().lower()
                for item in configured_accounts
                if str(item or "").strip()
            }
        )
    )
    requested_account = str(account or "").strip().lower() or None
    if not authority_accounts or (
        requested_account and requested_account not in authority_accounts
    ):
        raise OptionPerformanceReadError("scope_unproven")
    selected_accounts = (
        (requested_account,) if requested_account else authority_accounts
    )
    broker_scope = normalize_broker(str(broker or "").strip()) if broker else None

    if basis == "opening_cohort" and contract_version == "v5":
        return _build_v5_opening_cohort_report(
            repo,
            opening_spec=period,
            config_key=config_key,
            selected_accounts=selected_accounts,
            broker_scope=broker_scope,
            symbol=symbol,
            leg_type=leg_type,
            strategy=strategy,
            group_by=tuple(group_by) if group_by is not None else (),
            include_rows=include_rows,
        )

    if basis == "evaluation":
        from src.application.performance.evaluation_service import build_evaluation_report

        try:
            return build_evaluation_report(repo, period=period, accounts=selected_accounts,
                                           broker=broker_scope, config_key=config_key, evidence_file=evidence_file,
                                           eval_view=eval_view, eval_strategy=eval_strategy, eval_symbol=eval_symbol,
                                           config=evaluation_config)
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, ArithmeticError) as exc:
            raise OptionPerformanceReadError("evaluation_input_invalid") from exc

    try:
        rows = ledger_api.trade_event_log(repo)
    except Exception as exc:
        raise OptionPerformanceReadError("ledger_read_failed") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise OptionPerformanceReadError("ledger_tuple_invalid")

    try:
        ledger_input_hash = _ledger_input_hash(rows)
        published = ledger_api.project_trade_event_log(rows)
    except Exception as exc:
        raise OptionPerformanceReadError("ledger_tuple_invalid") from exc

    fatal_reasons = _fatal_projection_reasons(
        published.diagnostics,
        accounts=set(selected_accounts),
        broker=broker_scope,
    )
    if fatal_reasons:
        raise OptionPerformanceReadError(*fatal_reasons)

    try:
        reduction = reduce_option_performance(
            published.ledger_projection,
            period=period,
            accounts=selected_accounts,
            broker=broker_scope,
            basis=basis,
        )
    except (PerformanceScopeError, TypeError, ValueError) as exc:
        raise OptionPerformanceReadError("ledger_tuple_invalid") from exc

    observed_brokers = {
        lot.contract_key.broker
        for lot in published.ledger_projection.lots
        if lot.contract_key.account in selected_accounts
        and (not broker_scope or lot.contract_key.broker == broker_scope)
    }
    if broker_scope:
        observed_brokers.add(broker_scope)
    return _serialize_report(
        reduction,
        config_key=str(config_key),
        accounts=selected_accounts,
        brokers=tuple(sorted(observed_brokers)),
        ledger_input_hash=ledger_input_hash,
        include_rows=include_rows,
        basis=basis,
    )


def _ledger_input_hash(rows: list[dict[str, Any]]) -> str:
    payload = json.dumps(
        rows,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _fatal_projection_reasons(
    diagnostics: Iterable[Any],
    *,
    accounts: set[str],
    broker: str | None,
) -> tuple[str, ...]:
    reasons: set[str] = set()
    for item in diagnostics:
        if str(getattr(item, "severity", "")) != "error":
            continue
        item_account = str(getattr(item, "account", "") or "").strip().lower()
        item_broker = normalize_broker(
            str(getattr(item, "broker", "") or "").strip()
        )
        if item_account and accounts and item_account not in accounts:
            continue
        if item_broker and broker and item_broker != broker:
            continue
        code = str(getattr(item, "code", "") or "").strip()
        if code in PERFORMANCE_PARTIAL_PROJECTION_CODES:
            continue
        reasons.add(
            "ledger_control_graph_invalid"
            if code in _CONTROL_GRAPH_CODES
            else "ledger_tuple_invalid"
        )
    return tuple(sorted(reasons))


def _serialize_report(
    reduction: PerformanceReduction,
    *,
    config_key: str,
    accounts: tuple[str, ...],
    brokers: tuple[str, ...],
    ledger_input_hash: str,
    include_rows: bool,
    basis: str,
) -> dict[str, Any]:
    period = reduction.period
    bundle = reduction.bundle
    freshness_as_of = datetime.fromtimestamp(
        (period.effective_end_exclusive_at_ms - 1) / 1000,
        tz=ZoneInfo(period.reporting_timezone),
    ).isoformat(timespec="milliseconds")
    result: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "basis": basis,
        "metric_semantics": _metric_semantics(basis),
        "period": {
            "kind": period.kind,
            "start_date": period.requested_start_date,
            "as_of_date": period.requested_end_date,
            "start_at_ms": period.effective_start_at_ms,
            "end_exclusive_at_ms": period.effective_end_exclusive_at_ms,
            "statistic_days": _json_value(period.statistic_days),
            "reporting_timezone": period.reporting_timezone,
            "freshness_status": "current" if period.is_current else "historical",
        },
        "scope": {
            "config_key": config_key,
            "accounts": list(accounts),
            "brokers": list(brokers),
        },
        "coverage": {
            "status": "complete",
            "complete_for": "full_query",
            "included_count": 1,
            "total_count": 1,
            "omitted_count": 0,
        },
        "freshness": {
            "status": "current" if period.is_current else "historical",
            "as_of": freshness_as_of,
        },
        "breakdowns": {} if basis == "cashflow" else {
            name: _json_value(reduction.breakdowns.get(name, ()))
            for name in (
                "opening_years",
                "opening_months",
                "accounts",
                "currencies",
                "leg_types",
                "attribution_strategies",
                "parent_universes",
                "symbols",
            )
        },
        "quality": {
            "status": _json_value(bundle["status"]),
            "missing": _json_value(bundle["missing"]),
            "diagnostics": [
                _json_value(item.to_dict()) for item in reduction.diagnostics
            ],
            "ledger_input_hash": ledger_input_hash,
        },
    }
    if basis == "cashflow":
        result["period_option_net_cashflow"] = _json_value(bundle["period_option_net_cashflow"])
        not_applicable_dist = {
            "status": "not_applicable",
            "reason": "cashflow_reconciliation_basis",
            "by_currency": {},
            "missing": [],
            "disclaimer": "以上为期权现金盈亏分布，不含指派后正股持有损益",
        }
        result["sell_option_cash_distribution"] = dict(not_applicable_dist)
        result["buy_option_cash_distribution"] = dict(not_applicable_dist)
    else:
        for name in (
            "option_net_cashflow",
            "sell_option_win_rate",
            "buy_option_win_rate",
            "sell_option_cash_distribution",
            "buy_option_cash_distribution",
            "option_return",
            "daily_occupied_capital",
        ):
            result[name] = _json_value(bundle[name])
    if include_rows:
        result["rows"] = [
            _fact_payload(item)
            for item in reduction.facts
            if item.state != "failed"
        ]
    if basis == "terminated":
        result["terminated_option_net_income"] = _income_payload(result.pop("option_net_cashflow"))
        for rows in result["breakdowns"].values():
            for row in rows:
                row["terminated_option_net_income"] = _income_payload(row.pop("option_net_cashflow"))
        for row in result.get("rows", []):
            row["terminated_option_net_income"] = row.pop("option_net_cashflow")
    return result


def _income_payload(cashflow: dict[str, Any]) -> dict[str, Any]:
    # Closed-share income has no open/terminated split.
    return {**cashflow, "by_currency": {currency: parts["total"]
                                       for currency, parts in cashflow["by_currency"].items()}}


def _metric_semantics(basis: str) -> dict[str, Any]:
    if basis == "cashflow":
        return {"period_option_net_cashflow": "cash_event_effective_time"}
    if basis == "opening_cohort":
        return _json_value({key: value for key, value in METRIC_SEMANTICS.items() if key != "period_option_net_cashflow"})
    return {
        "terminated_option_net_income": "terminal_event_time",
        "rows": "terminal_event_time", "breakdowns": "terminal_event_time",
        "option_return": {"selection": "terminal_event_time", "numerator": "terminated_option_net_income"},
        "sell_option_win_rate": "terminal_event_time", "buy_option_win_rate": "terminal_event_time",
        "daily_occupied_capital": "period_overlap_including_carry_in",
    }


def _fact_payload(fact: WeightedOptionFact) -> dict[str, Any]:
    return {
        "fact_id": fact.fact_id,
        "open_lot_id": fact.open_lot_id,
        "open_event_id": fact.open_event_id,
        "terminal_event_id": fact.terminal_event_id,
        "account": fact.account,
        "broker": fact.broker,
        "symbol": fact.symbol,
        "currency": fact.currency,
        "leg_type": fact.leg_type,
        "attribution_strategy": fact.attribution_strategy,
        "strategy_group_id": fact.strategy_group_id,
        "source_stock_lot_id": fact.source_lot_id,
        "opened_at_ms": fact.opened_at_ms,
        "terminal_at_ms": fact.terminal_at_ms,
        "expiration_ymd": fact.expiration_ymd,
        "terminal_kind": fact.terminal_kind,
        "state": fact.state,
        "strike": _json_value(fact.strike),
        "multiplier": _json_value(fact.multiplier),
        "contracts": fact.contracts,
        "opening_option_cash": _json_value(fact.opening_option_cash),
        "opening_actual_fee": _json_value(fact.opening_actual_fee),
        "terminal_option_cash": _json_value(fact.terminal_option_cash),
        "terminal_actual_fee": _json_value(fact.terminal_actual_fee),
        "option_net_cashflow": _json_value(fact.option_net_cashflow),
        "occupied_capital": _json_value(fact.occupied_capital),
        "capital_days": _json_value(fact.capital_days),
        "win_eligible": fact.win_eligible,
        "win": fact.win,
        "status": _json_value(fact.status),
        "missing": _json_value(fact.missing),
    }


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _build_v5_opening_cohort_report(
    repo: Any,
    *,
    opening_spec: PeriodWindow | OpeningCohortOpeningRange | OpeningCohortWindow,
    config_key: str,
    selected_accounts: tuple[str, ...],
    broker_scope: str | None,
    symbol: str | None,
    leg_type: str | None,
    strategy: str | None,
    group_by: tuple[str, ...],
    include_rows: bool,
) -> dict[str, Any]:
    if not isinstance(opening_spec, (OpeningCohortOpeningRange, OpeningCohortWindow)):
        raise ValueError("v5 opening_cohort requires an OpeningCohortOpeningRange or OpeningCohortWindow")

    try:
        rows = ledger_api.trade_event_log(repo)
    except Exception as exc:
        raise OptionPerformanceReadError("ledger_read_failed") from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise OptionPerformanceReadError("ledger_tuple_invalid")

    try:
        ledger_input_hash = _ledger_input_hash(rows)
    except Exception as exc:
        raise OptionPerformanceReadError("ledger_tuple_invalid") from exc

    tz = ZoneInfo(REPORTING_TIMEZONE)
    accounts_set = set(selected_accounts)

    if isinstance(opening_spec, OpeningCohortOpeningRange):
        try:
            available_events = ledger_api.resolve_effective_economic_event_times(
                rows,
                end_exclusive_ms=opening_spec.report_now_ms + 1,
                accounts=accounts_set,
                broker=broker_scope,
            )
        except Exception as exc:
            raise OptionPerformanceReadError("ledger_tuple_invalid") from exc
        latest_available_date = (
            datetime.fromtimestamp(available_events[-1][2] / 1000, tz=tz).date().isoformat()
            if available_events
            else None
        )
        # Note: OpeningCohortObservationRangeError propagates directly to query.py -> INPUT_ERROR.
        window = resolve_opening_cohort_observation_window(
            opening_spec,
            latest_ledger_event_date=latest_available_date,
        )
    else:
        window = opening_spec

    try:
        observed_events = ledger_api.resolve_effective_economic_event_times(
            rows,
            end_exclusive_ms=window.observation_end_exclusive_ms,
            accounts=accounts_set,
            broker=broker_scope,
        )
        published = ledger_api.project_trade_event_log_as_of(
            rows,
            observation_end_exclusive_ms=window.observation_end_exclusive_ms,
        )
    except Exception as exc:
        raise OptionPerformanceReadError("ledger_tuple_invalid") from exc

    fatal_reasons = _fatal_projection_reasons(
        published.diagnostics,
        accounts=accounts_set,
        broker=broker_scope,
    )
    if fatal_reasons:
        raise OptionPerformanceReadError(*fatal_reasons)

    try:
        reduction = reduce_opening_cohort_performance(
            published.ledger_projection,
            window=window,
            accounts=selected_accounts,
            broker=broker_scope,
            symbol=symbol,
            leg_type=leg_type,
            strategy=strategy,
            group_by=group_by,
        )
    except (PerformanceScopeError, TypeError, ValueError) as exc:
        raise OptionPerformanceReadError("ledger_tuple_invalid") from exc

    observed_brokers = {
        lot.contract_key.broker
        for lot in published.ledger_projection.lots
        if lot.contract_key.account in accounts_set
        and (not broker_scope or lot.contract_key.broker == broker_scope)
    }
    if broker_scope:
        observed_brokers.add(broker_scope)

    return _serialize_v5_opening_cohort_report(
        reduction,
        config_key=str(config_key),
        accounts=selected_accounts,
        brokers=tuple(sorted(observed_brokers)),
        symbol=symbol,
        leg_type=leg_type,
        strategy=strategy,
        group_by=group_by,
        ledger_input_hash=ledger_input_hash,
        observed_events=observed_events,
        include_rows=include_rows,
    )


def _coverage_cutoff_status(
    *,
    accounts: tuple[str, ...],
    observation_date: str,
    latest_ledger_event_date: str | None,
    account_latest_event_dates: Mapping[str, str | None],
) -> str:
    """Strict 4-tier mutually exclusive priority order."""
    if latest_ledger_event_date is None:
        return "no_events_in_scope"
    if observation_date > latest_ledger_event_date:
        return "observation_after_latest_event"
    if len(accounts) > 1 and len(set(account_latest_event_dates.values())) > 1:
        return "account_event_dates_divergent"
    return "unproven_from_events_only"


def _serialize_v5_opening_cohort_report(
    reduction: OpeningCohortReduction,
    *,
    config_key: str,
    accounts: tuple[str, ...],
    brokers: tuple[str, ...],
    symbol: str | None,
    leg_type: str | None,
    strategy: str | None,
    group_by: tuple[str, ...],
    ledger_input_hash: str,
    observed_events: tuple[tuple[str, str, int, str, str], ...],
    include_rows: bool,
) -> dict[str, Any]:
    window = reduction.window
    tz = ZoneInfo(window.reporting_timezone)
    latest_ms = observed_events[-1][2] if observed_events else None
    latest_date = (
        datetime.fromtimestamp(latest_ms / 1000, tz=tz).date().isoformat()
        if latest_ms is not None
        else None
    )
    data_as_of = (
        datetime.fromtimestamp(latest_ms / 1000, tz=tz).isoformat(timespec="milliseconds")
        if latest_ms is not None
        else None
    )
    account_latest_ms: dict[str, int] = {}
    for acc, _brk, ev_ms, _eid, _etype in observed_events:
        if acc not in account_latest_ms or ev_ms > account_latest_ms[acc]:
            account_latest_ms[acc] = ev_ms
    account_latest_event_dates: dict[str, str | None] = {
        acc: (
            datetime.fromtimestamp(account_latest_ms[acc] / 1000, tz=tz).date().isoformat()
            if acc in account_latest_ms
            else None
        )
        for acc in accounts
    }
    cutoff_status = _coverage_cutoff_status(
        accounts=accounts,
        observation_date=window.observation_date,
        latest_ledger_event_date=latest_date,
        account_latest_event_dates=account_latest_event_dates,
    )
    freshness_as_of = datetime.fromtimestamp(
        (window.observation_end_exclusive_ms - 1) / 1000,
        tz=tz,
    ).isoformat(timespec="milliseconds")

    result: dict[str, Any] = {
        "schema_version": REPORT_V5_SCHEMA_VERSION,
        "basis": "opening_cohort",
        "metric_semantics": {
            "opening_cohort": "opening_cohort_dual_window.v5",
        },
        "metadata": {
            "schema_version": REPORT_V5_SCHEMA_VERSION,
            "basis": "opening_cohort",
            "opening_start": window.opening_start,
            "opening_end": window.opening_end,
            "observation_date": window.observation_date,
            "observation_date_source": window.observation_date_source,
            "latest_ledger_event_date": latest_date,
            "data_as_of": data_as_of,
            "account_latest_event_dates": account_latest_event_dates,
            "data_coverage_cutoff": None,
            "coverage_cutoff_status": cutoff_status,
            "timezone": window.reporting_timezone,
            "accounts": list(accounts),
            "ledger_input_hash": ledger_input_hash,
        },
        "scope": {
            "config_key": config_key,
            "accounts": list(accounts),
            "brokers": list(brokers),
            "filters": {
                "symbol": symbol,
                "leg_type": leg_type,
                "strategy": strategy,
                "group_by": list(group_by),
            },
        },
        "lifecycle": _json_value(reduction.lifecycle),
        "cohort_cashflow": _json_value(reduction.cohort_cashflow),
        "cohort_income": _json_value(reduction.cohort_income),
        "trade_quality": _json_value(reduction.trade_quality),
        "capital_efficiency": _json_value(reduction.capital_efficiency),
        "quality": {
            "status": _json_value(reduction.quality_status),
            "missing": _json_value(reduction.quality_missing),
            "diagnostics": [
                _json_value(item.to_dict()) for item in reduction.diagnostics
            ],
            "ledger_input_hash": ledger_input_hash,
        },
        "coverage": {
            "status": "complete",
            "complete_for": "full_query",
            "included_count": 1,
            "total_count": 1,
            "omitted_count": 0,
        },
        "freshness": {
            "status": window.freshness_status,
            "as_of": freshness_as_of,
        },
    }
    if group_by:
        result["groups"] = _json_value(reduction.groups)
    if include_rows:
        result["rows"] = [
            _v5_fact_payload(item)
            for item in reduction.facts
            if item.state != "failed"
        ]
    return result


def _v5_fact_payload(fact: CohortShareFact) -> dict[str, Any]:
    return {
        "fact_id": fact.fact_id,
        "open_lot_id": fact.open_lot_id,
        "open_event_id": fact.open_event_id,
        "terminal_event_id": fact.terminal_event_id,
        "account": fact.account,
        "broker": fact.broker,
        "symbol": fact.symbol,
        "currency": fact.currency,
        "leg_type": fact.leg_type,
        "strategy": fact.strategy,
        "strategy_group_id": fact.strategy_group_id,
        "source_stock_lot_id": fact.source_lot_id,
        "opened_at_ms": fact.opened_at_ms,
        "terminal_at_ms": fact.terminal_at_ms,
        "expiration_ymd": fact.expiration_ymd,
        "terminal_kind": fact.terminal_kind,
        "state": fact.state,
        "strike": _json_value(fact.strike),
        "multiplier": _json_value(fact.multiplier),
        "contracts": fact.contracts,
        "opening_gross_cashflow": _json_value(fact.opening_gross_cash),
        "opening_fees": _json_value(fact.opening_fee_cash),
        "opening_net_cashflow": _json_value(fact.opening_net_cash),
        "subsequent_gross_cashflow": _json_value(fact.subsequent_gross_cash),
        "subsequent_fees": _json_value(fact.subsequent_fee_cash),
        "subsequent_net_cashflow": _json_value(fact.subsequent_net_cash),
        "cumulative_net_cashflow": _json_value(fact.cumulative_net_cash),
        "occupied_capital": _json_value(fact.occupied_capital),
        "holding_days": _json_value(fact.holding_days),
        "capital_days": _json_value(fact.capital_days),
        "status": _json_value(fact.status),
        "missing": _json_value(fact.missing),
        **{key: _json_value(val) for key, val in fact.research.items()},
    }


__all__ = [
    "OptionPerformanceReadError",
    "REPORT_SCHEMA_VERSION",
    "REPORT_V5_SCHEMA_VERSION",
    "build_option_period_performance",
]
