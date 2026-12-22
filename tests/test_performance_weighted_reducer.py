from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from domain.domain.ledger import (
    ContractKey,
    TradeEvent,
    project_resumable_trade_events,
    project_trade_events,
)
from domain.domain.ledger.events import LedgerDiagnostic
from domain.domain.trade_contract_identity import derive_trade_side
from domain.domain.performance.models import MetricStatus
from domain.domain.performance.period import PeriodRequest, normalize_performance_period
from domain.domain.performance.weighted_reducer import (
    PerformanceScopeError,
    reduce_option_performance,
)
from src.application.cash_conversion import attach_trade_event_cash_conversions

def _daily(reduction, currency="USD"):
    return reduction.bundle["daily_occupied_capital"]["by_currency"][currency]






@pytest.mark.parametrize("close_at,expected", [
    ("2026-09-01T12:00:00", "0"),
])
def test_daily_capital_zero_short_and_future_closes(close_at, expected):
    events = [
        _event("a-open", "open", "2026-09-01T12:00:00", lot_id="lot"),
        _event("z-close", "close", close_at, target_lot_id="lot", close_type="buy_to_close"),
    ]
    result = reduce_option_performance(project_trade_events(events),
                                      period=_period(now="2026-09-01T23:59:59.999"))
    assert _daily(result)["amount"] == Decimal(expected)




def test_daily_capital_isolates_scope_currency_and_fee_evidence():
    events = [
        _event("lx", "open", "2026-08-20T00:00:00", lot_id="lx", fee_basis=None),
        _event("sy", "open", "2026-08-20T00:00:00", lot_id="sy",
               key=_key(account="sy", symbol="0700.HK"), currency="HKD"),
        _event("ib", "open", "2026-08-20T00:00:00", lot_id="ib",
               key=_key(broker="ibkr")),
    ]
    projection = project_trade_events(events)
    result = reduce_option_performance(projection, period=_period(),
                                       accounts=("lx", "sy"), broker="富途")
    assert set(result.bundle["daily_occupied_capital"]["by_currency"]) == {"USD", "HKD"}
    assert _daily(result)["amount"] == _daily(result, "HKD")["amount"] == Decimal("10000")
    scoped = reduce_option_performance(projection, period=_period(), account="sy", broker="富途")
    assert scoped.bundle["daily_occupied_capital"]["by_currency"] == {
        "HKD": {"amount": Decimal("10000"), "status": MetricStatus.OBSERVED, "missing": ()}
    }




@pytest.mark.parametrize("details", [{}])
def test_daily_capital_carry_in_economic_diagnostics_fail_closed(details):
    projection = project_trade_events([
        _event("carry", "open", "2026-08-20T00:00:00", lot_id="carry"),
        _event("fresh", "open", "2026-09-01T00:00:00", lot_id="fresh"),
    ])
    diagnostic = LedgerDiagnostic(event_id="bad", severity="warning", code="economic_adjust_invalid",
                                  message="test", account="lx", broker="富途", details=details)
    result = reduce_option_performance(replace(projection, diagnostics=[diagnostic]), period=_period())
    assert _daily(result)["amount"] is None
    assert "economic_adjust_invalid" in _daily(result)["missing"]


def test_daily_capital_empty_and_closed_before_window_are_valid_zero():
    assert reduce_option_performance(project_trade_events([]), period=_period()).bundle[
        "daily_occupied_capital"] == {"by_currency": {}}
    events = [
        _event("open", "open", "2026-08-20T00:00:00", lot_id="lot"),
        _event("close", "close", "2026-08-21T00:00:00", target_lot_id="lot",
               close_type="buy_to_close"),
    ]
    result = reduce_option_performance(project_trade_events(events), period=_period())
    assert _daily(result) == {"amount": Decimal(0), "status": MetricStatus.OBSERVED, "missing": ()}


def test_daily_capital_excludes_stock_lots_and_does_not_require_cash_fx():
    opened = _event("open", "open", "2026-08-20T00:00:00", lot_id="lot", price=2)
    projection = project_trade_events([replace(opened, raw_payload={"side": "BUY"})])
    long_lot = replace(projection.lots[0], position_side="long")
    stock_lot = replace(long_lot, lot_id="stock", asset_type="stock", currency="HKD")
    result = reduce_option_performance(
        replace(projection, lots=[long_lot, stock_lot]), period=_period(),
    )
    assert result.bundle["daily_occupied_capital"]["by_currency"] == {
        "USD": {"amount": Decimal(200), "status": MetricStatus.OBSERVED, "missing": ()},
    }


@pytest.mark.parametrize("period_request", [{"period": "month", "month": "2026-08"}])
def test_daily_capital_historical_periods_clip_both_ends(period_request):
    projection = project_trade_events([
        _event("open", "open", "2026-07-01T00:00:00", lot_id="lot"),
        _event("close", "close", "2026-08-16T00:00:00", target_lot_id="lot",
               close_type="buy_to_close"),
    ])
    period = normalize_performance_period(PeriodRequest(**period_request), report_now_ms=_ms("2026-09-02T00:00:00"))
    result = reduce_option_performance(projection, period=period)
    held_days = Decimal(15 if period_request["period"] == "month" else 46)
    assert _daily(result)["amount"] == (Decimal(10000)*held_days/period.statistic_days).quantize(Decimal("0.000001"))



_TZ = ZoneInfo("Asia/Shanghai")


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=_TZ).timestamp() * 1000)


@dataclass(frozen=True)
class _Leg:
    """Fixture leg: the contract key plus the position side it was opened with.

    §9.2 step 3 removed ``position_side`` from ``ContractKey``, so the side now
    travels as the trade side on the event payload instead of on the key.
    """

    key: ContractKey
    side: str = "short"


def _key(
    *,
    account: str = "lx",
    broker: str = "futu",
    symbol: str = "NVDA",
    option_type: str = "put",
    side: str = "short",
    strike: float = 100,
    expiration: str = "2026-09-30",
) -> _Leg:
    return _Leg(
        key=ContractKey.from_values(
            broker=broker,
            account=account,
            underlying_symbol=symbol,
            option_type=option_type,
            strike=strike,
            expiration_ymd=expiration,
        ),
        side=side,
    )


def _event(
    event_id: str,
    event_type: str,
    at: str,
    *,
    key: _Leg | None = None,
    lot_id: str | None = None,
    target_lot_id: str | None = None,
    contracts: int = 1,
    price: float = 1,
    fee: float = 0,
    fee_basis: str | None = "actual",
    close_type: str | None = None,
    raw: dict | None = None,
    fx_rate: float = 7,
    currency: str = "USD",
    multiplier: int = 100,
) -> TradeEvent:
    leg = key or _key()
    payload = dict(raw or {})
    payload["side"] = derive_trade_side(event_type, leg.side) or ""
    if fee_basis:
        payload["fee_provenance"] = {
            "basis": fee_basis,
            "amount": fee,
            "source": "test",
        }
    if close_type:
        payload["close_type"] = close_type
    event = TradeEvent(
        event_id=event_id,
        event_type=event_type,
        event_time_ms=_ms(at),
        contract_key=leg.key,
        contracts=contracts,
        price=price,
        currency=currency,
        source="test",
        multiplier=multiplier,
        fees=0 if fee_basis == "estimated" else fee,
        lot_id=lot_id,
        target_lot_id=target_lot_id,
        raw_payload=payload,
    )
    return attach_trade_event_cash_conversions(
        event,
        fx_payload={
            "rates": {f"{currency}CNY": fx_rate},
            "timestamp": datetime.fromtimestamp(
                event.event_time_ms / 1000,
                tz=timezone.utc,
            ).isoformat(),
        },
        observed_at_ms=event.event_time_ms + 1,
    )


def _period(
    *,
    kind: str = "mtd",
    as_of: str | None = None,
    now: str = "2026-09-02T12:00:00",
):
    return normalize_performance_period(
        PeriodRequest(period=kind, as_of_date=as_of),
        report_now_ms=_ms(now),
    )


def _project_and_reduce(events, **kwargs):
    projection = project_trade_events(events)
    return projection, reduce_option_performance(projection, period=_period(), **kwargs)






@pytest.mark.parametrize('fee_basis', [None, 'estimated'])
def test_terminated_basis_missing_actual_fee_is_not_zero_or_gross(fee_basis):
    result = reduce_option_performance(project_trade_events([
        _event('open', 'open', '2026-08-20T10:00:00', lot_id='lot'),
        _event('end', 'close', '2026-09-02T10:00:00', target_lot_id='lot', price=.2, fee_basis=fee_basis, close_type='buy_to_close'),
    ]), period=_period(), basis='terminated')
    assert result.bundle['option_net_cashflow']['by_currency']['USD']['total']['amount'] is None
    assert result.bundle['option_net_cashflow']['cny_total']['amount'] is None




def _reduce_with_lx_diagnostic(projection, diagnostic):
    return reduce_option_performance(
        replace(projection, diagnostics=[diagnostic]),
        period=_period(),
        account="lx",
    )




def test_period_normalization_and_cohort_use_effective_opening_date() -> None:
    current = _period()
    assert current.requested_start_date == "2026-09-01"
    assert current.effective_end_exclusive_at_ms == _ms("2026-09-02T12:00:00") + 1
    assert current.statistic_days == Decimal(129600001) / Decimal(86400000)

    historical = _period(kind="ytd", as_of="2026-09-01")
    assert historical.requested_start_date == "2026-01-01"
    assert historical.effective_end_exclusive_at_ms == _ms("2026-09-02T00:00:00")
    natural_month = normalize_performance_period(
        PeriodRequest(period="month", month="2026-08"),
        report_now_ms=_ms("2026-09-02T12:00:00"),
    )
    assert natural_month.requested_start_date == "2026-08-01"
    assert natural_month.effective_end_exclusive_at_ms == _ms("2026-09-01T00:00:00")

    adjusted = project_trade_events(
        [
            _event("open", "open", "2026-08-31T10:00:00", lot_id="lot-1"),
            _event(
                "adjust",
                "adjust",
                "2026-09-02T10:00:00",
                target_lot_id="lot-1",
                contracts=0,
                price=0,
                raw={"patch": {"opened_at": _ms("2026-09-01T10:00:00")}},
            ),
        ]
    )
    reduction = reduce_option_performance(adjusted, period=current)
    assert [(fact.open_event_id, fact.opened_at_ms) for fact in reduction.facts] == [
        ("open", _ms("2026-09-01T10:00:00"))
    ]


def test_same_millisecond_open_precedes_its_terminal_event_regardless_of_ids() -> None:
    events = [
        _event("a-close", "close", "2026-09-01T10:00:00", target_lot_id="lot-1", close_type="buy_to_close"),
        _event("z-open", "open", "2026-09-01T10:00:00", lot_id="lot-1"),
    ]

    first = project_trade_events(events)
    second = project_trade_events(list(reversed(events)))

    assert first.diagnostics == second.diagnostics == []
    assert first.lots == second.lots
    assert first.lots[0].contracts_open == 0
    assert first.allocations[0].close_event_id == "a-close"


def test_weighted_partial_closes_conserve_contracts_cash_and_capital() -> None:
    short_key = _key(side="short", option_type="put")
    long_key = _key(side="long", option_type="call", strike=110)
    events = [
        _event(
            "short-open",
            "open",
            "2026-09-01T10:00:00",
            key=short_key,
            lot_id="short-lot",
            contracts=3,
            price=2,
            fee=0.9,
        ),
        _event(
            "short-close",
            "close",
            "2026-09-02T10:00:00",
            key=short_key,
            target_lot_id="short-lot",
            price=1,
            fee=0.1,
            close_type="buy_to_close",
        ),
        _event(
            "long-open",
            "open",
            "2026-09-01T10:00:00",
            key=long_key,
            lot_id="long-lot",
            contracts=2,
            price=1,
            fee=0.2,
        ),
        _event(
            "long-close",
            "close",
            "2026-09-02T10:00:00",
            key=long_key,
            target_lot_id="long-lot",
            price=2,
            fee=0.1,
            close_type="sell_to_close",
        ),
    ]
    period = _period()
    first = reduce_option_performance(project_trade_events(events), period=period)
    second = reduce_option_performance(project_trade_events(list(reversed(events))), period=period)

    assert first.facts == second.facts
    assert len([fact for fact in first.facts if fact.state == "open"]) == 2
    assert sum(fact.contracts for fact in first.facts if fact.open_lot_id == "short-lot") == 3
    assert sum(fact.contracts for fact in first.facts if fact.open_lot_id == "long-lot") == 2
    cash = first.bundle["option_net_cashflow"]["by_currency"]["USD"]
    assert cash["terminated"]["amount"] == Decimal("199.400000")
    assert cash["open"]["amount"] == Decimal("299.300000")
    assert cash["total"]["amount"] == Decimal("498.700000")
    assert first.bundle["sell_option_win_rate"]["rate"] == Decimal("1.000000000000")
    assert first.bundle["buy_option_win_rate"]["rate"] == Decimal("1.000000000000")
    option_return = first.bundle["option_return"]["by_currency"]["USD"]
    assert option_return["capital_days"] > 0
    assert option_return["average_occupied_capital"] > 0
    assert option_return["status"] == MetricStatus.OBSERVED


def test_cny_total_converts_each_event_once_after_contract_share_allocation() -> None:
    events = [
        _event(
            "open",
            "open",
            "2026-09-01T10:00:00",
            lot_id="lot-1",
            contracts=2,
            price=0.003333335,
            fx_rate=7,
        ),
        _event(
            "close-1",
            "close",
            "2026-09-01T11:00:00",
            target_lot_id="lot-1",
            price=0,
            close_type="buy_to_close",
            fx_rate=7,
        ),
        _event(
            "close-2",
            "close",
            "2026-09-01T12:00:00",
            target_lot_id="lot-1",
            price=0,
            close_type="buy_to_close",
            fx_rate=7,
        ),
    ]

    reduction = reduce_option_performance(
        project_trade_events(events),
        period=_period(),
    )

    assert reduction.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"][
        "amount"
    ] == Decimal("0.666668")
    assert reduction.bundle["option_net_cashflow"]["cny_total"]["amount"] == Decimal(
        "4.666669"
    )


def test_fee_evidence_degrades_cash_without_overriding_lifecycle_win_rules() -> None:
    expiry_key = _key(side="short", option_type="call", strike=120)
    assignment_key = _key(side="short", option_type="put", strike=95)
    exercise_key = _key(side="long", option_type="call", strike=110)
    close_key = _key(side="long", option_type="put", strike=90)
    worthless_key = _key(side="long", option_type="call", strike=130)
    projection = project_trade_events(
        [
            _event(
                "expiry-open",
                "open",
                "2026-09-01T09:00:00",
                key=expiry_key,
                lot_id="expiry-lot",
                fee_basis=None,
            ),
            _event(
                "expiry",
                "expire_close",
                "2026-09-01T16:00:00",
                key=expiry_key,
                target_lot_id="expiry-lot",
                price=0,
                fee_basis=None,
                close_type="expire_auto_close",
            ),
            _event(
                "assignment-open",
                "open",
                "2026-09-01T09:00:00",
                key=assignment_key,
                lot_id="assignment-lot",
            ),
            _event(
                "assignment",
                "assignment",
                "2026-09-01T16:00:00",
                key=assignment_key,
                target_lot_id="assignment-lot",
                price=0,
                close_type="assignment",
            ),
            _event(
                "exercise-open",
                "open",
                "2026-09-01T09:00:00",
                key=exercise_key,
                lot_id="exercise-lot",
            ),
            _event(
                "exercise",
                "exercise",
                "2026-09-01T16:00:00",
                key=exercise_key,
                target_lot_id="exercise-lot",
                price=0,
                fee_basis=None,
                close_type="exercise",
            ),
            _event(
                "worthless-open",
                "open",
                "2026-09-01T09:00:00",
                key=worthless_key,
                lot_id="worthless-lot",
            ),
            _event(
                "worthless",
                "expire_close",
                "2026-09-01T16:00:00",
                key=worthless_key,
                target_lot_id="worthless-lot",
                price=0,
                close_type="expire_auto_close",
            ),
            _event(
                "long-open",
                "open",
                "2026-09-01T09:00:00",
                key=close_key,
                lot_id="long-lot",
            ),
            _event(
                "long-close",
                "close",
                "2026-09-01T16:00:00",
                key=close_key,
                target_lot_id="long-lot",
                price=2,
                fee=0.2,
                fee_basis="estimated",
                close_type="sell_to_close",
            ),
        ]
    )
    reduction = reduce_option_performance(projection, period=_period())

    cash = reduction.bundle["option_net_cashflow"]["by_currency"]["USD"]
    assert cash["total"]["status"] == MetricStatus.PARTIAL
    assert set(cash["total"]["missing"]) == {
        "exercise_fee_missing",
        "fee_estimated",
        "fee_missing",
    }
    assert reduction.bundle["sell_option_win_rate"] == {
        "winning_contracts": 1,
        "eligible_contracts": 2,
        "rate": Decimal("0.500000000000"),
        "status": MetricStatus.OBSERVED,
        "missing": (),
    }
    buy_win = reduction.bundle["buy_option_win_rate"]
    assert buy_win["status"] == MetricStatus.PARTIAL
    assert buy_win["rate"] is None
    assert buy_win["eligible_contracts"] == 1
    assert buy_win["winning_contracts"] == 0
    assert buy_win["missing"] == ("fee_estimated",)


def test_unresolved_after_expiry_keeps_total_cash_but_nulls_split_and_return() -> None:
    conflict_key = _key(expiration="2026-09-01", strike=110)
    projection = project_trade_events(
        [
            _event(
                "open",
                "open",
                "2026-09-01T10:00:00",
                key=_key(expiration="2026-09-01"),
                lot_id="lot-1",
                price=2,
            ),
            _event(
                "conflict-open",
                "open",
                "2026-09-01T10:00:00",
                key=conflict_key,
                lot_id="conflict-lot",
                price=2,
            ),
            _event(
                "conflict-close",
                "close",
                "2026-09-02T10:00:00",
                key=conflict_key,
                target_lot_id="conflict-lot",
                price=1,
                close_type="ambiguous_terminal",
            ),
        ]
    )
    reduction = reduce_option_performance(
        projection,
        period=_period(as_of="2026-09-02", now="2026-09-03T10:00:00"),
    )

    assert [(fact.state, fact.contracts) for fact in reduction.facts] == [
        ("unresolved_after_expiry", 1),
        ("unresolved_after_expiry", 1),
    ]
    assert {reason for fact in reduction.facts for reason in fact.missing} >= {
        "terminal_evidence_conflict",
        "terminal_evidence_missing",
    }
    assert _daily(reduction)["amount"] is None
    assert set(_daily(reduction)["missing"]) == {
        "terminal_evidence_conflict", "terminal_evidence_missing",
    }
    cash = reduction.bundle["option_net_cashflow"]["by_currency"]["USD"]
    assert cash["total"]["amount"] == Decimal("300.000000")
    assert cash["total"]["status"] == MetricStatus.OBSERVED
    assert cash["open"]["amount"] is None
    assert cash["terminated"]["amount"] is None
    assert set(cash["open"]["missing"]) == {
        "terminal_evidence_conflict",
        "terminal_evidence_missing",
    }
    assert reduction.bundle["option_return"]["by_currency"]["USD"]["rate"] is None
    assert reduction.bundle["sell_option_win_rate"]["status"] == MetricStatus.PARTIAL


def test_strategy_is_exclusive_grouping_and_parent_universes_only_include_sellers() -> None:
    common = {
        "strategy": "combo_yield",
        "strategy_group_id": "combo_yield:csp-lc",
    }
    cc_common = {
        "strategy": "combo_yield",
        "strategy_group_id": "combo_yield:cc-lp",
    }
    specs = [
        ("standalone-csp", _key(side="short", option_type="put", strike=90), {}),
        ("standalone-cc", _key(side="short", option_type="call", strike=140), {}),
        ("csp-put", _key(side="short", option_type="put", strike=100), {**common, "leg_role": "funding_put"}),
        ("csp-call", _key(side="long", option_type="call", strike=110), {**common, "leg_role": "participation_call"}),
        ("cc-call", _key(side="short", option_type="call", strike=120), {**cc_common, "leg_role": "short_call"}),
        ("cc-put", _key(side="long", option_type="put", strike=100), {**cc_common, "leg_role": "long_put"}),
        (
            "wheel-call",
            _key(side="short", option_type="call", strike=130),
            {"strategy": "wheel", "leg_role": "wheel_call", "source_stock_lot_id": "stock-1"},
        ),
    ]
    projection = project_trade_events(
        [
            _event(
                event_id,
                "open",
                "2026-09-01T10:00:00",
                key=key,
                lot_id=f"lot-{event_id}",
                raw=metadata,
            )
            for event_id, key, metadata in specs
        ]
    )
    reduction = reduce_option_performance(projection, period=_period())

    assert sorted({fact.attribution_strategy for fact in reduction.facts}) == [
        "cc",
        "cc_lp",
        "csp",
        "csp_lc",
        "wheel",
    ]
    assert {fact.leg_type: fact.opening_option_cash > 0 for fact in reduction.facts} == {
        "buy_call": False,
        "buy_put": False,
        "sell_call": True,
        "sell_put": True,
    }
    parents = {
        row["key"]: row["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"]
        for row in reduction.breakdowns["parent_universes"]
    }
    assert parents == {"cc": Decimal("300.000000"), "csp": Decimal("200.000000")}
    assert {
        fact.open_event_id: fact.membership.parent_universe
        for fact in reduction.facts
    } == {
        "cc-call": "cc",
        "cc-put": None,
        "csp-call": None,
        "csp-put": "csp",
        "standalone-cc": "cc",
        "standalone-csp": "csp",
        "wheel-call": "cc",
    }
    assert all(
        fact.leg_type.startswith("sell_")
        for fact in reduction.facts
        if fact.attribution_strategy in {"csp", "cc", "wheel"}
    )


def test_combo_attribution_rejects_cross_broker_membership() -> None:
    metadata = {
        "strategy": "combo_yield",
        "strategy_group_id": "combo_yield:cross-broker",
    }
    projection, reduction = _project_and_reduce(
        [
            _event(
                "put",
                "open",
                "2026-09-01T10:00:00",
                key=_key(broker="futu", side="short", option_type="put", strike=100),
                lot_id="put-lot",
                raw={**metadata, "leg_role": "funding_put"},
            ),
            _event(
                "call",
                "open",
                "2026-09-01T10:00:00",
                key=_key(broker="ibkr", side="long", option_type="call", strike=110),
                lot_id="call-lot",
                raw={**metadata, "leg_role": "participation_call"},
            ),
        ]
    )

    assert "csp_lc_membership_incomplete" in {item.code for item in projection.diagnostics}
    assert "csp_lc" not in {fact.attribution_strategy for fact in reduction.facts}
    assert reduction.bundle["status"] == MetricStatus.PARTIAL


def test_incomplete_combo_buyer_remains_unassigned() -> None:
    projection, reduction = _project_and_reduce(
        [
            _event(
                "call",
                "open",
                "2026-09-01T10:00:00",
                key=_key(side="long", option_type="call", strike=110),
                lot_id="call-lot",
                raw={
                    "strategy": "combo_yield",
                    "strategy_group_id": "combo_yield:pending",
                    "leg_role": "participation_call",
                },
            )
        ]
    )

    assert projection.diagnostics == []
    assert reduction.facts[0].attribution_strategy == "unassigned"
    assert reduction.facts[0].strategy_group_id is None
    assert "strategy_attribution_conflict" in reduction.facts[0].missing


def test_strategy_clear_changes_wheel_call_back_to_cc() -> None:
    key = _key(side="short", option_type="call")
    _projection, reduction = _project_and_reduce(
        [
            _event(
                "open",
                "open",
                "2026-09-01T10:00:00",
                key=key,
                lot_id="call-lot",
                raw={
                    "strategy": "wheel",
                    "leg_role": "wheel_call",
                    "source_stock_lot_id": "stock-1",
                },
            ),
            _event(
                "clear",
                "adjust",
                "2026-09-01T11:00:00",
                key=key,
                contracts=0,
                target_lot_id="call-lot",
                fee_basis=None,
                raw={
                    "patch": {
                        "strategy": None,
                        "leg_role": None,
                        "source_stock_lot_id": None,
                    }
                },
            ),
        ]
    )

    assert [fact.attribution_strategy for fact in reduction.facts] == ["cc"]
    assert reduction.bundle["status"] == MetricStatus.OBSERVED




def test_conflicting_strategy_metadata_falls_back_to_base_leg_membership() -> None:
    resumable = project_resumable_trade_events(
        [
            _event(
                "open",
                "open",
                "2026-09-01T10:00:00",
                lot_id="lot-1",
                raw={
                    "strategy_group_id": "combo_yield:other",
                    "strategy_snapshot": {
                        "strategy": "combo_yield",
                        "strategy_group_id": "combo_yield:pair",
                        "leg_role": "funding_put",
                    },
                },
            )
        ],
        entry_mode="full",
    )
    assert resumable.state is not None
    resumed = project_resumable_trade_events(
        [],
        initial_state=resumable.state,
        entry_mode="tail",
    )
    projection = resumed.to_projection_result()

    reduction = reduce_option_performance(projection, period=_period())
    fact = reduction.facts[0]

    assert resumed.eligible is True
    assert projection.diagnostics == []
    assert fact.attribution_strategy == "csp"
    assert fact.membership.parent_universe == "csp"
    assert fact.strategy_group_id is None
    assert fact.membership.issues == ("strategy_attribution_conflict",)
    cash_total = reduction.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]
    assert cash_total["status"] == MetricStatus.OBSERVED


def test_explicit_standalone_strategy_must_match_the_signed_leg() -> None:
    projection = project_trade_events(
        [
            _event(
                "open",
                "open",
                "2026-09-01T10:00:00",
                key=_key(side="short", option_type="call"),
                lot_id="lot-1",
                raw={"strategy": "csp"},
            )
        ]
    )

    fact = reduce_option_performance(projection, period=_period()).facts[0]

    assert fact.attribution_strategy == "cc"
    assert fact.membership.parent_universe == "cc"
    assert fact.membership.issues == ("strategy_attribution_conflict",)


def test_diagnostics_are_filtered_after_projection_and_missing_dimensions_fail_safe() -> None:
    projection = project_trade_events([_event("open", "open", "2026-09-01T10:00:00", lot_id="lot-1")])
    other_account = LedgerDiagnostic(
        event_id="sy-warning",
        severity="warning",
        code="economic_adjust_invalid",
        message="test",
        account="sy",
        broker="futu",
    )
    scoped = _reduce_with_lx_diagnostic(projection, other_account)
    assert scoped.bundle["status"] == MetricStatus.OBSERVED

    unscoped = replace(other_account, event_id="unknown", account=None, broker=None)
    fail_safe = _reduce_with_lx_diagnostic(projection, unscoped)
    assert fail_safe.bundle["status"] == MetricStatus.PARTIAL
    assert fail_safe.bundle["missing"] == ("economic_adjust_invalid",)

    error = replace(unscoped, severity="error")
    isolated = _reduce_with_lx_diagnostic(projection, error)
    assert isolated.bundle["status"] == MetricStatus.PARTIAL
    assert isolated.bundle["missing"] == ("economic_adjust_invalid",)


def test_diagnostics_outside_opening_cohort_preserve_cohort_but_period_fails_closed() -> None:
    projection = project_trade_events(
        [
            _event("aug-open", "open", "2026-08-01T10:00:00", lot_id="aug-lot"),
            _event("sep-open", "open", "2026-09-01T10:00:00", lot_id="sep-lot"),
        ]
    )
    old_lot_diagnostic = LedgerDiagnostic(
        event_id="aug-bad-adjust",
        severity="warning",
        code="economic_adjust_invalid",
        message="test",
        details={"target_lot_id": "aug-lot"},
        account="lx",
        broker="futu",
    )

    reduction = reduce_option_performance(
        replace(projection, diagnostics=[old_lot_diagnostic]),
        period=_period(),
    )

    assert [fact.open_lot_id for fact in reduction.facts] == ["sep-lot"]
    assert reduction.diagnostics == ()
    for field in ("option_net_cashflow", "option_return"):
        usd = reduction.bundle[field]["by_currency"]["USD"]
        assert usd.get("total", usd)["status"] == MetricStatus.OBSERVED
    assert reduction.bundle["period_option_net_cashflow"]["status"] == MetricStatus.PARTIAL
    assert reduction.bundle["status"] == MetricStatus.PARTIAL

    unprovable_opening_time = replace(
        old_lot_diagnostic,
        details={
            "target_lot_id": "aug-lot",
            "cohort_time_unreliable": True,
        },
    )
    fail_safe = reduce_option_performance(
        replace(projection, diagnostics=[unprovable_opening_time]),
        period=_period(),
    )
    assert fail_safe.bundle["status"] == MetricStatus.PARTIAL
    assert fail_safe.bundle["missing"] == ("economic_adjust_invalid",)

    expiration_only = project_trade_events(
        [
            _event("aug-open", "open", "2026-08-01T10:00:00", lot_id="aug-lot"),
            _event(
                "aug-expiration-adjust",
                "adjust",
                "2026-08-02T10:00:00",
                target_lot_id="aug-lot",
                contracts=0,
                price=0,
                raw={"patch": {"expiration_ymd": "2026-07-31"}},
            ),
            _event("sep-open", "open", "2026-09-01T10:00:00", lot_id="sep-lot"),
        ]
    )
    expiration_reduction = reduce_option_performance(
        expiration_only,
        period=_period(),
    )
    assert [fact.open_lot_id for fact in expiration_reduction.facts] == ["sep-lot"]
    assert expiration_reduction.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]["status"] == MetricStatus.OBSERVED
    assert expiration_reduction.bundle["option_return"]["by_currency"]["USD"]["status"] == MetricStatus.OBSERVED
    assert expiration_reduction.bundle["period_option_net_cashflow"]["status"] == MetricStatus.PARTIAL
    assert expiration_reduction.bundle["status"] == MetricStatus.PARTIAL


def test_currency_conflict_fails_only_the_affected_scoped_allocation() -> None:
    lx_key = _key(account="lx")
    sy_key = _key(account="sy", broker="ibkr")
    lx_close = replace(
        _event(
            "lx-close",
            "close",
            "2026-09-02T10:00:00",
            key=lx_key,
            target_lot_id="lx-lot",
            close_type="buy_to_close",
            price=2,
        ),
        currency="HKD",
    )
    projection = project_trade_events(
        [
            _event(
                "lx-open",
                "open",
                "2026-09-01T10:00:00",
                key=lx_key,
                lot_id="lx-lot",
            ),
            lx_close,
            _event(
                "sy-open",
                "open",
                "2026-09-01T10:00:00",
                key=sy_key,
                lot_id="sy-lot",
            ),
        ]
    )

    sy = reduce_option_performance(
        projection,
        period=_period(),
        account="sy",
        broker="ibkr",
    )
    assert [fact.account for fact in sy.facts] == ["sy"]
    assert [fact.broker for fact in sy.facts] == ["ibkr"]
    assert sy.bundle["status"] == MetricStatus.OBSERVED

    aggregate = reduce_option_performance(projection, period=_period())
    assert [fact.account for fact in aggregate.facts] == ["lx", "sy"]
    assert aggregate.bundle["status"] == MetricStatus.PARTIAL
    assert aggregate.bundle["missing"] == ("currency_conflict",)
    assert _daily(aggregate)["amount"] is None
    assert _daily(aggregate)["missing"] == ("currency_conflict",)
    usd_cash = aggregate.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]
    assert usd_cash["amount"] is None
    assert usd_cash["status"] == MetricStatus.PARTIAL
    assert aggregate.bundle["sell_option_win_rate"]["rate"] is None
    assert aggregate.bundle["sell_option_win_rate"]["status"] == MetricStatus.PARTIAL
    assert aggregate.bundle["option_return"]["by_currency"]["USD"]["rate"] is None
    account_rows = {row["key"]: row for row in aggregate.breakdowns["accounts"]}
    assert account_rows["lx"]["status"] == MetricStatus.PARTIAL
    assert account_rows["sy"]["status"] == MetricStatus.OBSERVED


@pytest.mark.parametrize(('side', 'option_type', 'principal', 'elapsed_ms', 'days', 'terminated'), [
    pytest.param("short", "call", "20000", 86_399_999, "1", False, id='False-86399999-1-short-call-20000'),
])
def test_occupied_time_floor_at_report_boundaries(side, option_type, principal, elapsed_ms, days, terminated):
    if terminated:
        opened = datetime.fromisoformat("2026-09-01T23:00:00")
        ended = opened + timedelta(milliseconds=elapsed_ms)
        key = _key(side=side, option_type=option_type)
    else:
        ended = datetime.fromisoformat("2026-09-03T00:00:00")
        opened = ended - timedelta(milliseconds=max(elapsed_ms, 2))
        key = _key(side=side, option_type=option_type, expiration="2026-09-02")
    events = [_event("floor-open", "open", opened.isoformat(), key=key,
                     lot_id="floor-lot", contracts=2, price=2, fee=1)]
    if terminated:
        events.append(_event("floor-close", "close", ended.isoformat(), key=key,
            target_lot_id="floor-lot", contracts=2, price=1, fee=0.5,
            close_type="buy_to_close" if side == "short" else "sell_to_close"))
        period = _period(now="2026-09-04T00:00:00")
    else:
        # Read just before expiry; expiry itself determines the open holding duration.
        period = _period(now=(ended - timedelta(milliseconds=2)).isoformat())
    reduction = reduce_option_performance(project_trade_events(events), period=period)
    fact, = reduction.facts
    expected_capital_days = Decimal(principal) * Decimal(days)
    assert fact.occupied_capital == Decimal(principal)
    assert fact.capital_days == expected_capital_days
    assert fact.state == ("terminated" if terminated else "open")
    expected_cash = Decimal("400" if side == "short" else "-400") - 1
    if terminated:
        expected_cash += Decimal("-200" if side == "short" else "200") - Decimal("0.5")
    assert fact.option_net_cashflow == expected_cash
    result = reduction.bundle["option_return"]["by_currency"]["USD"]
    assert result["capital_days"] == expected_capital_days
    assert result["average_occupied_capital"] == (expected_capital_days / period.statistic_days).quantize(Decimal("0.000001"))
    assert result["rate"] == (expected_cash * period.statistic_days / expected_capital_days).quantize(Decimal("0.000000000001"))
    assert result["annualized_rate"] == (expected_cash * 365 / expected_capital_days).quantize(Decimal("0.000000000001"))




@pytest.mark.parametrize("elapsed_ms,contracts,strike,unresolved,expected_issue", [
    (0, 1, 100, None, None),
    (1, 0, 100, None, "capital_identity_missing"),
    (1, 1, 0, None, "capital_non_positive"),
])
def test_occupied_time_floor_preserves_invalid_and_unresolved_guards(elapsed_ms, contracts, strike, unresolved, expected_issue):
    from domain.domain.performance.weighted_reducer import _capital

    lot, = project_trade_events([_event("guard-open", "open", "2026-09-01T10:00:00", lot_id="guard-lot")]).lots
    lot = replace(lot, contract_key=replace(lot.contract_key, strike=strike))
    occupied, capital_days, missing = _capital(lot, contracts=contracts,
        opened_at_ms=lot.opened_at_ms, end_at_ms=lot.opened_at_ms + elapsed_ms,
        unresolved_reason=unresolved)
    if expected_issue:
        assert capital_days is None
        assert missing == {expected_issue}
    else:
        assert occupied == capital_days == Decimal("10000")
        assert missing == set()




@pytest.mark.parametrize(('fee_basis', 'cohort_partial'), [
    pytest.param("estimated", True, id='True-estimated'),
])
def test_bundle_status_includes_supplemental_fee_quality_without_changing_cohort(fee_basis, cohort_partial):
    from domain.domain.ledger.cash_facts import OptionFeeCashEvent

    carry = _event("carry", "open", "2026-08-20T00:00:00", lot_id="carry", currency="CNY")
    events = [carry]
    if cohort_partial:
        events.extend([
            _event("fresh", "open", "2026-09-01T00:00:00", lot_id="fresh", currency="CNY"),
            _event("close", "close", "2026-09-02T00:00:00", target_lot_id="fresh",
                   close_type="cause_pending", currency="CNY"),
        ])
    projection = project_trade_events(events)
    baseline = reduce_option_performance(projection, period=_period())
    fee = OptionFeeCashEvent("supplement", carry.event_id, _ms("2026-09-01T00:00:00"),
                             "CNY", Decimal(-1), fee_basis, "fixture")
    result = reduce_option_performance(projection, period=_period(), fee_cash_events=(fee,), fee_mode="simulated")
    period_status = "estimated" if fee_basis == "estimated" else "observed"
    assert result.bundle["period_option_net_cashflow"]["status"] == period_status
    assert result.bundle["status"] == ("partial" if cohort_partial else period_status)
    assert result.facts == baseline.facts
    assert result.breakdowns == baseline.breakdowns
    for field in ("option_net_cashflow", "sell_option_win_rate", "buy_option_win_rate", "option_return"):
        assert result.bundle[field] == baseline.bundle[field]


def test_all_bases_cross_period_partial_termination_and_legacy_contract() -> None:
    events = [
        _event("carry", "open", "2026-08-20T10:00:00", lot_id="carry", contracts=3, price=10, fee=3, fx_rate=7),
        _event("aug-close", "close", "2026-08-31T10:00:00", target_lot_id="carry",
               price=2, fee=1, close_type="buy_to_close", fx_rate=7),
        _event("sep-close", "close", "2026-09-02T10:00:00", target_lot_id="carry",
               price=3, fee=2, close_type="buy_to_close", fx_rate=6),
        _event("fresh", "open", "2026-09-01T10:00:00", lot_id="fresh", price=5, fee=1, fx_rate=7),
    ]
    projection = project_trade_events(events)
    period = _period()

    cohort = reduce_option_performance(projection, period=period, basis="opening_cohort")
    terminated = reduce_option_performance(projection, period=period, basis="terminated")
    cashflow = reduce_option_performance(projection, period=period, basis="cashflow")
    legacy = reduce_option_performance(projection, period=period, basis=None)

    assert [(f.open_lot_id, f.state, f.contracts) for f in cohort.facts] == [("fresh", "open", 1)]
    assert "period_option_net_cashflow" not in cohort.bundle
    assert cohort.bundle["status"] == MetricStatus.OBSERVED
    assert cohort.bundle["missing"] == ()
    assert cohort.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] == Decimal("499")
    assert cohort.bundle["option_net_cashflow"]["by_currency"]["USD"]["open"]["amount"] == Decimal("499")
    assert cohort.bundle["option_net_cashflow"]["by_currency"]["USD"]["terminated"]["amount"] == Decimal("0")
    assert cohort.bundle["option_net_cashflow"]["cny_total"]["amount"] == Decimal("3493")
    assert cohort.bundle["sell_option_win_rate"]["status"] == MetricStatus.NOT_APPLICABLE
    assert cohort.bundle["option_return"]["by_currency"]["USD"]["status"] == MetricStatus.OBSERVED
    assert cohort.breakdowns["symbols"][0]["key"] == "NVDA"
    assert cohort.diagnostics == ()

    assert [(f.open_lot_id, f.terminal_event_id, f.state, f.contracts) for f in terminated.facts] == [
        ("carry", "sep-close", "terminated", 1)
    ]
    assert "period_option_net_cashflow" not in terminated.bundle
    assert terminated.bundle["status"] == MetricStatus.OBSERVED
    assert terminated.bundle["missing"] == ()
    assert terminated.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] == Decimal("697")
    assert terminated.bundle["option_net_cashflow"]["by_currency"]["USD"]["terminated"]["amount"] == Decimal("697")
    assert terminated.bundle["option_net_cashflow"]["by_currency"]["USD"]["open"]["amount"] == Decimal("0")
    assert terminated.bundle["option_net_cashflow"]["cny_total"]["amount"] == Decimal("5181")
    assert terminated.bundle["sell_option_win_rate"]["rate"] == Decimal("1.000000000000")
    assert terminated.bundle["daily_occupied_capital"] == cohort.bundle["daily_occupied_capital"]
    assert terminated.breakdowns["symbols"][0]["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] == Decimal("697")

    assert cashflow.facts == ()
    assert cashflow.breakdowns == {}
    assert cashflow.diagnostics == ()
    assert set(cashflow.bundle) == {"period_option_net_cashflow", "status", "missing"}
    assert cashflow.bundle["status"] == MetricStatus.OBSERVED
    assert cashflow.bundle["missing"] == ()
    assert cashflow.bundle["period_option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] == Decimal("197")
    assert cashflow.bundle["period_option_net_cashflow"]["cny_total"]["amount"] == Decimal("1681")
    assert cashflow.cashflow_facts == cohort.cashflow_facts == terminated.cashflow_facts == legacy.cashflow_facts

    assert legacy.facts == cohort.facts
    assert legacy.breakdowns == cohort.breakdowns
    assert legacy.diagnostics == cohort.diagnostics
    assert legacy.bundle == {
        **cohort.bundle,
        "period_option_net_cashflow": cashflow.bundle["period_option_net_cashflow"],
    }


def test_all_bases_expired_pending_and_failed_lots_and_diagnostic_scope() -> None:
    events = [
        _event("expired-carry", "open", "2026-08-20T09:00:00", lot_id="expired-carry",
               key=_key(expiration="2026-09-01"), price=2),
        _event("failed-carry", "open", "2026-08-20T10:00:00", lot_id="failed-carry", price=3),
        _event("fresh", "open", "2026-09-01T10:00:00", lot_id="fresh", price=5),
    ]
    diagnostic = LedgerDiagnostic(
        event_id="bad-adjust",
        severity="warning",
        code="economic_adjust_invalid",
        message="carry adjustment failed",
        details={"target_lot_id": "failed-carry"},
        account="lx",
        broker="futu",
    )
    projection = replace(project_trade_events(events), diagnostics=[diagnostic])
    period = _period()

    cohort = reduce_option_performance(projection, period=period, basis="opening_cohort")
    terminated = reduce_option_performance(projection, period=period, basis="terminated")
    cashflow = reduce_option_performance(projection, period=period, basis="cashflow")
    legacy = reduce_option_performance(projection, period=period, basis=None)

    assert [f.open_lot_id for f in cohort.facts] == ["fresh"]
    assert cohort.diagnostics == ()
    assert cohort.bundle["status"] == MetricStatus.OBSERVED
    assert cohort.bundle["missing"] == ()
    assert cohort.bundle["daily_occupied_capital"]["by_currency"]["USD"]["status"] == MetricStatus.PARTIAL

    assert [(f.open_lot_id, f.state, f.missing) for f in terminated.facts] == [
        ("expired-carry", "unresolved_after_expiry", ("terminal_evidence_missing",)),
        ("failed-carry", "failed", ("economic_adjust_invalid",)),
    ]
    assert terminated.diagnostics == (diagnostic,)
    assert terminated.bundle["status"] == MetricStatus.PARTIAL
    assert set(terminated.bundle["missing"]) == {"economic_adjust_invalid", "terminal_evidence_missing"}
    assert terminated.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] is None
    assert terminated.bundle["option_net_cashflow"]["cny_total"]["amount"] is None

    assert cashflow.facts == ()
    assert cashflow.breakdowns == {}
    assert cashflow.diagnostics == ()
    assert cashflow.bundle["status"] == MetricStatus.PARTIAL
    assert "economic_adjust_invalid" in cashflow.bundle["missing"]

    assert legacy.facts == cohort.facts
    assert legacy.diagnostics == ()
    assert legacy.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]["status"] == MetricStatus.OBSERVED
    assert legacy.bundle["period_option_net_cashflow"]["status"] == MetricStatus.PARTIAL
    assert legacy.bundle["status"] == MetricStatus.PARTIAL
    assert legacy.bundle["missing"] == ("economic_adjust_invalid",)


def test_terminated_zero_price_cause_pending_and_counterexamples() -> None:
    period = _period()
    opened = _event("open", "open", "2026-08-20T10:00:00", lot_id="lot", price=3, fee=1, fx_rate=7)
    zero_pending = _event(
        "pending", "close", "2026-09-02T10:00:00", target_lot_id="lot",
        price=0, fee=0, close_type="cause_pending", fx_rate=7,
    )

    proved = reduce_option_performance(project_trade_events([opened, zero_pending]), period=period, basis="terminated")
    fact = proved.facts[0]
    assert fact.option_net_cashflow == Decimal("299")
    assert fact.cash_missing == ()
    assert fact.win_missing == ("close_reason_pending",)
    assert fact.missing == ("close_reason_pending",)
    assert fact.status == MetricStatus.PARTIAL
    assert proved.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"] == {
        "amount": Decimal("299"),
        "status": MetricStatus.OBSERVED,
        "missing": (),
    }
    assert proved.bundle["option_net_cashflow"]["cny_total"]["amount"] == Decimal("2093")
    assert proved.bundle["option_return"]["by_currency"]["USD"]["rate"] is not None
    assert proved.bundle["sell_option_win_rate"]["rate"] is None
    assert proved.bundle["sell_option_win_rate"]["missing"] == ("close_reason_pending",)
    assert proved.bundle["status"] == MetricStatus.PARTIAL
    assert proved.bundle["missing"] == ("close_reason_pending",)

    # Counter-example 1: nonzero price cause_pending cannot earn revenue.
    nonzero_pending = _event(
        "pending", "close", "2026-09-02T10:00:00", target_lot_id="lot",
        price=0.5, fee=0, close_type="cause_pending", fx_rate=7,
    )
    nonzero_result = reduce_option_performance(
        project_trade_events([opened, nonzero_pending]), period=period, basis="terminated",
    )
    assert nonzero_result.facts[0].option_net_cashflow is None
    assert "close_reason_pending" in nonzero_result.facts[0].cash_missing
    assert nonzero_result.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] is None
    assert nonzero_result.bundle["option_net_cashflow"]["cny_total"]["amount"] is None
    assert nonzero_result.bundle["option_return"]["by_currency"]["USD"]["rate"] is None

    # Counter-example 2: zero-price cause_pending with another row-level quality issue
    # does not qualify for stripping close_reason_pending from revenue.
    conflict_open = _event(
        "open", "open", "2026-08-20T10:00:00", lot_id="lot", price=3, fee=1, fx_rate=7,
        raw={"strategy": "combo_yield", "strategy_group_id": "combo_yield:incomplete", "leg_role": "funding_put"},
    )
    conflict_result = reduce_option_performance(
        project_trade_events([conflict_open, zero_pending]), period=period, basis="terminated",
    )
    assert conflict_result.facts[0].option_net_cashflow is None
    assert "close_reason_pending" in conflict_result.facts[0].cash_missing
    assert conflict_result.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] is None
    assert conflict_result.bundle["option_net_cashflow"]["cny_total"]["amount"] is None


def test_all_bases_missing_cny_and_group_level_partial_propagation() -> None:
    period = _period()

    opened_no_fx = _event("open", "open", "2026-09-01T10:00:00", lot_id="lot", price=3)
    raw = dict(opened_no_fx.raw_payload)
    raw.pop("cash_conversions")
    opened_no_fx = replace(opened_no_fx, raw_payload=raw)
    closed = _event("close", "close", "2026-09-02T10:00:00", target_lot_id="lot", price=1, close_type="buy_to_close")
    missing_cny_projection = project_trade_events([opened_no_fx, closed])

    for basis in ("opening_cohort", "terminated", "cashflow", None):
        result = reduce_option_performance(missing_cny_projection, period=period, basis=basis)
        assert result.bundle["status"] == MetricStatus.PARTIAL
        assert "cash_conversion_missing" in result.bundle["missing"]
        if basis == "cashflow":
            cny = result.bundle["period_option_net_cashflow"]["cny_total"]
            native = result.bundle["period_option_net_cashflow"]["by_currency"]["USD"]["total"]
        else:
            cny = result.bundle["option_net_cashflow"]["cny_total"]
            native = result.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]
        assert native["amount"] == Decimal("200")
        assert native["status"] == MetricStatus.OBSERVED
        assert cny["amount"] is None
        assert cny["status"] == MetricStatus.PARTIAL
        assert "cash_conversion_missing" in cny["missing"]

    conflict_open = _event(
        "conflict-open", "open", "2026-09-01T10:00:00", lot_id="conflict-lot", price=3,
        raw={"strategy": "combo_yield", "strategy_group_id": "combo_yield:solo", "leg_role": "funding_put"},
    )
    conflict_close = _event(
        "conflict-close", "close", "2026-09-02T10:00:00",
        target_lot_id="conflict-lot", price=1, close_type="buy_to_close",
    )
    group_partial_projection = project_trade_events([conflict_open, conflict_close])

    for basis in ("opening_cohort", "terminated", None):
        result = reduce_option_performance(group_partial_projection, period=period, basis=basis)
        assert result.bundle["option_net_cashflow"]["by_currency"]["USD"]["total"]["status"] == MetricStatus.OBSERVED
        assert result.bundle["option_return"]["by_currency"]["USD"]["status"] == MetricStatus.OBSERVED
        assert result.breakdowns["leg_types"][0]["status"] == MetricStatus.OBSERVED
        strategy_row = result.breakdowns["attribution_strategies"][0]
        assert strategy_row["status"] == MetricStatus.PARTIAL
        assert strategy_row["missing"] == ("strategy_attribution_conflict",)
        assert result.bundle["status"] == MetricStatus.PARTIAL
        assert result.bundle["missing"] == ("strategy_attribution_conflict",)

    cashflow_only = reduce_option_performance(group_partial_projection, period=period, basis="cashflow")
    assert cashflow_only.breakdowns == {}
    assert cashflow_only.bundle["status"] == MetricStatus.OBSERVED
    assert cashflow_only.bundle["missing"] == ()


def test_scope_precedence_global_combo_counts_and_exception_ordering() -> None:
    period = _period()
    projection = project_trade_events([
        _event("lx-open", "open", "2026-09-01T10:00:00", key=_key(account="lx"), lot_id="lx-lot"),
        _event("sy-open", "open", "2026-09-01T10:00:00", key=_key(account="sy"), lot_id="sy-lot"),
    ])
    # Single account takes precedence over accounts, after accounts is validated.
    lx_only = reduce_option_performance(projection, period=period, account=" LX ", accounts=("sy",), basis="opening_cohort")
    assert [fact.account for fact in lx_only.facts] == ["lx"]
    sy_only = reduce_option_performance(projection, period=period, account="   ", accounts=("SY",), basis="opening_cohort")
    assert [fact.account for fact in sy_only.facts] == ["sy"]
    with pytest.raises(ValueError, match="accounts must contain nonblank account names"):
        reduce_option_performance(projection, period=period, account="lx", accounts=())

    # Global combo-group counts span all effective open events across periods.
    combo_meta = {"strategy": "combo_yield", "strategy_group_id": "combo_yield:cross-month"}
    cross_month_combo = project_trade_events([
        _event("aug-put", "open", "2026-08-25T10:00:00", key=_key(side="short", option_type="put", strike=100),
               lot_id="aug-put-lot", raw={**combo_meta, "leg_role": "funding_put"}),
        _event("sep-call", "open", "2026-09-01T10:00:00", key=_key(side="long", option_type="call", strike=110),
               lot_id="sep-call-lot", raw={**combo_meta, "leg_role": "participation_call"}),
    ])
    sep_cohort = reduce_option_performance(cross_month_combo, period=period, basis="opening_cohort")
    assert [(f.open_lot_id, f.attribution_strategy, f.missing) for f in sep_cohort.facts] == [
        ("sep-call-lot", "csp_lc", ())
    ]
    assert sep_cohort.bundle["status"] == MetricStatus.OBSERVED

    # Exception trigger ordering: basis -> accounts -> broker -> fatal diagnostic -> incomplete opens -> unknown allocation lot.
    fatal_diag = LedgerDiagnostic(
        event_id="fatal", severity="error", code="unknown_fatal_error", message="boom", account="lx", broker="futu",
    )
    closed_proj = project_trade_events([
        _event("o1", "open", "2026-09-01T10:00:00", lot_id="lot-1"),
        _event("c1", "close", "2026-09-02T10:00:00", target_lot_id="lot-1", close_type="buy_to_close"),
    ])
    unknown_alloc = replace(closed_proj.allocations[0], target_lot_id="missing-lot")
    broken_all = replace(
        closed_proj,
        diagnostics=[fatal_diag],
        effective_open_events=[],
        allocations=[unknown_alloc],
    )
    with pytest.raises(ValueError, match="basis must be terminated, opening_cohort, or cashflow"):
        reduce_option_performance(broken_all, period=period, basis="invalid", accounts=(), broker="")
    with pytest.raises(ValueError, match="accounts must contain nonblank account names"):
        reduce_option_performance(broken_all, period=period, basis="opening_cohort", accounts=(), broker="")
    with pytest.raises(ValueError, match="broker must be nonblank"):
        reduce_option_performance(broken_all, period=period, basis="opening_cohort", broker=" ")
    with pytest.raises(PerformanceScopeError, match="ledger projection contains an in-scope error"):
        reduce_option_performance(broken_all, period=period, basis="opening_cohort")
    with pytest.raises(PerformanceScopeError, match="effective opening facts are incomplete"):
        reduce_option_performance(replace(broken_all, diagnostics=[]), period=period, basis="opening_cohort")
    with pytest.raises(PerformanceScopeError, match="economic allocation targets an unknown lot"):
        reduce_option_performance(
            replace(closed_proj, allocations=[unknown_alloc]), period=period, basis="opening_cohort",
        )


# Frozen public-entry characterization of the independent cash distribution.
# These expected values are deliberately independent of reducer helpers.
_CASH_PNL_DISCLAIMER = "以上为期权现金盈亏分布，不含指派后正股持有损益"
_EMPTY_CASH_PNL_CURRENCY = {
    "lot_count": 0,
    "winning_lots": 0,
    "losing_lots": 0,
    "breakeven_lots": 0,
    "winning_contracts": 0,
    "losing_contracts": 0,
    "breakeven_contracts": 0,
    "excluded_open_contracts": 0,
    "avg_win_per_contract": None,
    "avg_loss_per_contract": None,
    "payoff_ratio": None,
    "expectancy_per_contract": None,
    "max_single_loss": None,
    "zero_losses_confirmed": False,
    "disclaimer": _CASH_PNL_DISCLAIMER,
    "status": MetricStatus.NOT_APPLICABLE,
    "missing": (),
}


def _expected_cash_pnl(by_currency, *, status, missing=()):
    return {
        "by_currency": by_currency,
        "disclaimer": _CASH_PNL_DISCLAIMER,
        "status": status,
        "missing": missing,
    }


@pytest.mark.parametrize("basis", [None, "opening_cohort", "terminated"])
def test_cash_distribution_characterization_empty(basis):
    result = reduce_option_performance(project_trade_events([]), period=_period(), basis=basis)
    for side in ("sell", "buy"):
        assert result.bundle[f"{side}_option_cash_distribution"] == _expected_cash_pnl(
            {}, status=MetricStatus.NOT_APPLICABLE,
        )


@pytest.mark.parametrize("basis", [None, "opening_cohort", "terminated"])
@pytest.mark.parametrize("position_side,metric_side", [("short", "sell"), ("long", "buy")])
def test_cash_distribution_characterization_split_lots_contracts_and_order(basis, position_side, metric_side):
    leg = _key(side=position_side)
    close_type = "buy_to_close" if position_side == "short" else "sell_to_close"
    # Cash by lot: +5 across 3 ended contracts, -8 across 3, -6 across 2,
    # and 0 across 4. Both the winner and breakeven lot contain losing slices.
    # The winning lot also has two residual contracts, which cannot enter means.
    closes = (
        ("z-win", 5, ((1, 8), (2, 1)), 0),
        # Put the largest loss before/after the other loss in sorted lot order.
        ("a-loss" if position_side == "short" else "z-loss", 3, ((1, 9), (2, 7)), 0),
        ("m-loss", 2, ((2, 7),), 1),
        ("b-even", 4, ((1, 8), (3, 4)), 0),
    )
    events = []
    for lot_id, contracts, slices, fee in closes:
        events.append(_event(
            f"{lot_id}-open", "open", "2026-09-01T10:00:00", key=leg,
            lot_id=lot_id, contracts=contracts, price=5, fee=fee, multiplier=1,
        ))
        for index, (quantity, short_price) in enumerate(slices):
            price = short_price if position_side == "short" else 10 - short_price
            events.append(_event(
                f"{lot_id}-close-{index}", "close", f"2026-09-02T{9 + index:02}:00:00",
                key=leg, target_lot_id=lot_id, contracts=quantity, price=price,
                fee=fee, multiplier=1, close_type=close_type,
            ))
    events.extend([
        _event("open-only", "open", "2026-09-01T10:00:00", key=leg,
               lot_id="open-only", contracts=5, multiplier=1),
        _event("hkd-open", "open", "2026-09-01T10:00:00", key=leg,
               lot_id="hkd", contracts=2, currency="HKD", multiplier=1),
        _event("hkd-close", "close", "2026-09-02T10:00:00", key=leg,
               target_lot_id="hkd", contracts=2, currency="HKD", multiplier=1,
               close_type=close_type),
        _event("cny-open", "open", "2026-09-01T10:00:00", key=leg,
               lot_id="cny", contracts=4, currency="CNY", multiplier=1),
        _event("other-open", "open", "2026-09-01T10:00:00",
               key=_key(side="long" if position_side == "short" else "short"),
               lot_id="other", currency="USD", fee_basis=None),
        _event("other-close", "close", "2026-09-02T10:00:00",
               key=_key(side="long" if position_side == "short" else "short"),
               target_lot_id="other", close_type="sell_to_close" if position_side == "short" else "buy_to_close"),
    ])
    projection = project_trade_events(events)
    assert projection.diagnostics == []
    result = reduce_option_performance(projection, period=_period(), basis=basis)
    expected_currencies = {}
    if basis != "terminated":
        expected_currencies["CNY"] = {**_EMPTY_CASH_PNL_CURRENCY, "excluded_open_contracts": 4}
    expected_currencies["HKD"] = {
        **_EMPTY_CASH_PNL_CURRENCY,
        "lot_count": 1, "breakeven_lots": 1, "breakeven_contracts": 2,
        "expectancy_per_contract": Decimal("0.000000"),
        "zero_losses_confirmed": True, "status": MetricStatus.OBSERVED,
    }
    expected_currencies["USD"] = {
        **_EMPTY_CASH_PNL_CURRENCY,
        "lot_count": 4, "winning_lots": 1, "losing_lots": 2, "breakeven_lots": 1,
        "winning_contracts": 3, "losing_contracts": 5, "breakeven_contracts": 4,
        "excluded_open_contracts": 0 if basis == "terminated" else 7,
        "avg_win_per_contract": Decimal("1.666667"),
        "avg_loss_per_contract": Decimal("2.800000"),
        "payoff_ratio": Decimal("0.595238214286"),
        "expectancy_per_contract": Decimal("-0.750000"),
        "max_single_loss": Decimal("-8.000000"),
        "status": MetricStatus.OBSERVED,
    }
    distribution = result.bundle[f"{metric_side}_option_cash_distribution"]
    assert distribution == _expected_cash_pnl(expected_currencies, status=MetricStatus.OBSERVED)
    assert list(distribution["by_currency"]) == list(expected_currencies)
    other_side = "buy" if metric_side == "sell" else "sell"
    assert result.bundle[f"{other_side}_option_cash_distribution"] == _expected_cash_pnl(
        {"USD": {**_EMPTY_CASH_PNL_CURRENCY, "status": MetricStatus.PARTIAL, "missing": ("fee_missing",)}},
        status=MetricStatus.PARTIAL, missing=("fee_missing",),
    )
    # Exercise actual projection/reduction ordering, including grouped consumers.
    reordered = reduce_option_performance(
        project_trade_events(list(reversed(events))), period=_period(), basis=basis,
    )
    assert reordered == result
    currency_rows = {row["key"]: row for row in result.breakdowns["currencies"]}
    for currency, expected in expected_currencies.items():
        assert currency_rows[currency][f"{metric_side}_option_cash_distribution"] == _expected_cash_pnl(
            {currency: expected}, status=expected["status"],
        )


@pytest.mark.parametrize("basis", ["opening_cohort", "terminated"])
@pytest.mark.parametrize("include_complete_lot", [False, True], ids=["all-incomplete", "complete-sibling"])
def test_cash_distribution_characterization_missing_evidence_excludes_whole_lot(basis, include_complete_lot):
    leg = _key(side="long")
    events = [
        _event("split-open", "open", "2026-09-01T10:00:00", key=leg,
               lot_id="split", contracts=2, price=1),
        _event("split-good", "close", "2026-09-02T09:00:00", key=leg,
               target_lot_id="split", price=4, close_type="sell_to_close"),
        _event("split-missing", "close", "2026-09-02T10:00:00", key=leg,
               target_lot_id="split", price=3, close_type="sell_to_close", fee_basis=None),
        _event("estimated-open", "open", "2026-09-01T10:00:00", key=leg,
               lot_id="estimated", fee=1, fee_basis="estimated"),
        _event("estimated-close", "close", "2026-09-02T10:00:00", key=leg,
               target_lot_id="estimated", price=2, close_type="sell_to_close", fee_basis="estimated"),
        _event("exercise-open", "open", "2026-09-01T10:00:00", key=leg,
               lot_id="exercise", currency="HKD"),
        _event("exercise-close", "exercise", "2026-09-02T10:00:00", key=leg,
               target_lot_id="exercise", price=0, currency="HKD", close_type="exercise", fee_basis=None),
        # An unrelated open fee gap is excluded, and cannot poison the distribution.
        _event("cny-open", "open", "2026-09-01T10:00:00", key=leg,
               lot_id="cny", currency="CNY", contracts=3, fee_basis=None),
    ]
    if include_complete_lot:
        events.extend([
            _event("good-open", "open", "2026-09-01T10:00:00", key=leg, lot_id="good", contracts=2),
            _event("good-close", "close", "2026-09-02T10:00:00", key=leg,
                   target_lot_id="good", contracts=2, price=2, close_type="sell_to_close"),
        ])
    result = reduce_option_performance(project_trade_events(events), period=_period(), basis=basis)
    assert [(fact.terminal_event_id, fact.option_net_cashflow, fact.cash_missing)
            for fact in result.facts if fact.open_lot_id == "split"] == [
        ("split-good", Decimal("300.000000"), ()),
        ("split-missing", None, ("fee_missing",)),
    ]
    expected_currencies = {}
    if basis == "opening_cohort":
        expected_currencies["CNY"] = {**_EMPTY_CASH_PNL_CURRENCY, "excluded_open_contracts": 3}
    expected_currencies.update({
        "HKD": {**_EMPTY_CASH_PNL_CURRENCY, "status": MetricStatus.PARTIAL,
                "missing": ("exercise_fee_missing",)},
        "USD": {**_EMPTY_CASH_PNL_CURRENCY, "status": MetricStatus.PARTIAL,
                "missing": ("fee_estimated", "fee_missing")},
    })
    if include_complete_lot:
        expected_currencies["USD"].update({
            "lot_count": 1, "winning_lots": 1, "winning_contracts": 2,
            "avg_win_per_contract": Decimal("100.000000"),
            "expectancy_per_contract": Decimal("100.000000"),
        })
    distribution = result.bundle["buy_option_cash_distribution"]
    assert distribution == _expected_cash_pnl(
        expected_currencies, status=MetricStatus.PARTIAL,
        missing=("exercise_fee_missing", "fee_estimated", "fee_missing"),
    )
    assert list(distribution["by_currency"]) == list(expected_currencies)
    assert result.bundle["sell_option_cash_distribution"] == _expected_cash_pnl(
        {}, status=MetricStatus.NOT_APPLICABLE,
    )


@pytest.mark.parametrize("loss_contracts,avg_loss,payoff,expectancy", [
    pytest.param(2, "0.000001", "2.000000000000", "0.000001", id="round-means-before-ratio"),
    pytest.param(3, "0.000000", None, "0.000000", id="loss-mean-rounds-to-zero"),
])
def test_cash_distribution_characterization_decimal_rounding(loss_contracts, avg_loss, payoff, expectancy):
    events = [
        _event("win-open", "open", "2026-09-01T10:00:00", lot_id="win",
               contracts=2, price=1, multiplier=1, fee=Decimal("0.000001")),
        _event("win-close", "close", "2026-09-02T10:00:00", target_lot_id="win",
               contracts=2, price=Decimal("0.999998"), multiplier=1, close_type="buy_to_close"),
        _event("loss-open", "open", "2026-09-01T10:00:00", lot_id="loss",
               contracts=loss_contracts, price=1, multiplier=1),
        _event("loss-close", "close", "2026-09-02T10:00:00", target_lot_id="loss",
               contracts=loss_contracts, price=1, multiplier=1, fee=Decimal("0.000001"),
               close_type="buy_to_close"),
    ]
    result = reduce_option_performance(project_trade_events(events), period=_period(), basis="terminated")
    assert result.bundle["sell_option_cash_distribution"] == _expected_cash_pnl({
        "USD": {
            **_EMPTY_CASH_PNL_CURRENCY,
            "lot_count": 2, "winning_lots": 1, "losing_lots": 1,
            "winning_contracts": 2, "losing_contracts": loss_contracts,
            "avg_win_per_contract": Decimal("0.000002"),
            "avg_loss_per_contract": Decimal(avg_loss),
            "payoff_ratio": Decimal(payoff) if payoff is not None else None,
            "expectancy_per_contract": Decimal(expectancy),
            "max_single_loss": Decimal("-0.000001"),
            "status": MetricStatus.OBSERVED,
        },
    }, status=MetricStatus.OBSERVED)


@pytest.mark.parametrize("event_type,close_type,side,close_price,expected_cash,win", [
    pytest.param("assignment", "assignment", "short", 0, "100.000000", False, id="assigned-short"),
    pytest.param("expire_close", "expire_auto_close", "long", 0, "-100.000000", False, id="expired-long"),
    pytest.param("exercise", "exercise", "long", 0, "-100.000000", None, id="exercised-long"),
    pytest.param("close", "cause_pending", "short", 0, "100.000000", None, id="zero-pending"),
])
def test_cash_distribution_characterization_cash_sign_is_independent_of_win(
    event_type, close_type, side, close_price, expected_cash, win,
):
    leg = _key(side=side)
    result = reduce_option_performance(project_trade_events([
        _event("open", "open", "2026-09-01T10:00:00", key=leg, lot_id="lot"),
        _event("end", event_type, "2026-09-02T10:00:00", key=leg,
               target_lot_id="lot", price=close_price, close_type=close_type),
    ]), period=_period(), basis="terminated")
    fact, = result.facts
    assert fact.win is win
    assert fact.option_net_cashflow == Decimal(expected_cash)
    metric_side = "sell" if side == "short" else "buy"
    expected = {**_EMPTY_CASH_PNL_CURRENCY, "lot_count": 1, "status": MetricStatus.OBSERVED}
    if side == "short":
        expected.update({
            "winning_lots": 1, "winning_contracts": 1,
            "avg_win_per_contract": Decimal("100.000000"),
            "expectancy_per_contract": Decimal("100.000000"), "zero_losses_confirmed": True,
        })
    else:
        expected.update({
            "losing_lots": 1, "losing_contracts": 1,
            "avg_loss_per_contract": Decimal("100.000000"),
            "expectancy_per_contract": Decimal("-100.000000"),
            "max_single_loss": Decimal("-100.000000"),
        })
    assert result.bundle[f"{metric_side}_option_cash_distribution"] == _expected_cash_pnl(
        {"USD": expected}, status=MetricStatus.OBSERVED,
    )


def test_cash_distribution_characterization_nonterminated_evidence_is_excluded():
    projection = project_trade_events([
        _event("expired", "open", "2026-09-01T10:00:00", lot_id="expired",
               key=_key(expiration="2026-09-01"), contracts=2, fee_basis=None),
        _event("failed", "open", "2026-09-01T10:00:00", lot_id="failed", contracts=3),
    ])
    diagnostic = LedgerDiagnostic(
        event_id="bad", severity="warning", code="economic_adjust_invalid", message="fixture",
        account="lx", broker="futu", details={"target_lot_id": "failed"},
    )
    result = reduce_option_performance(
        replace(projection, diagnostics=[diagnostic]), period=_period(), basis="terminated",
    )
    assert [(fact.state, fact.contracts) for fact in result.facts] == [
        ("unresolved_after_expiry", 2), ("failed", 3),
    ]
    assert result.bundle["status"] == MetricStatus.PARTIAL
    assert result.bundle["sell_option_cash_distribution"] == _expected_cash_pnl({
        "USD": {**_EMPTY_CASH_PNL_CURRENCY, "excluded_open_contracts": 5},
    }, status=MetricStatus.NOT_APPLICABLE)


@pytest.mark.parametrize("basis", [None, "opening_cohort", "terminated"])
def test_cash_distribution_characterization_only_selected_terminal_slices_enter_lot(basis):
    projection = project_trade_events([
        _event("carry", "open", "2026-08-20T10:00:00", lot_id="carry", contracts=3, price=2),
        _event("aug", "close", "2026-08-31T10:00:00", target_lot_id="carry",
               price=5, fee_basis=None, close_type="buy_to_close"),
        _event("sep", "close", "2026-09-02T10:00:00", target_lot_id="carry",
               price=1, close_type="buy_to_close"),
    ])
    result = reduce_option_performance(projection, period=_period(), basis=basis)
    expected_currencies = {}
    if basis == "terminated":
        assert [(fact.terminal_event_id, fact.contracts) for fact in result.facts] == [("sep", 1)]
        expected_currencies["USD"] = {
            **_EMPTY_CASH_PNL_CURRENCY,
            "lot_count": 1, "winning_lots": 1, "winning_contracts": 1,
            "avg_win_per_contract": Decimal("100.000000"),
            "expectancy_per_contract": Decimal("100.000000"),
            "zero_losses_confirmed": True, "status": MetricStatus.OBSERVED,
        }
    else:
        assert result.facts == ()
    assert result.bundle["sell_option_cash_distribution"] == _expected_cash_pnl(
        expected_currencies,
        status=MetricStatus.OBSERVED if basis == "terminated" else MetricStatus.NOT_APPLICABLE,
    )


@pytest.mark.parametrize("overflow,message", [
    (True, "allocation contracts exceed the opening lot"),
    (False, "opening fee allocations do not conserve"),
])
def test_cash_distribution_characterization_invalid_allocations_fail_before_statistics(overflow, message):
    projection = project_trade_events([
        _event("open", "open", "2026-09-01T10:00:00", lot_id="lot", contracts=3, fee=1),
        _event("end", "close", "2026-09-02T10:00:00", target_lot_id="lot", close_type="buy_to_close"),
    ])
    allocation, = projection.allocations
    # Both errors are present in the overflow case; quantity validation wins.
    invalid = replace(
        allocation, contracts=4 if overflow else 1,
        allocated_open_fee=replace(allocation.allocated_open_fee, amount=Decimal("2")),
    )
    with pytest.raises(PerformanceScopeError) as exc:
        reduce_option_performance(replace(projection, allocations=[invalid]), period=_period(), basis="opening_cohort")
    assert type(exc.value) is PerformanceScopeError
    assert str(exc.value) == message
