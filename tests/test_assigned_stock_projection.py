from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from domain.domain.assigned_stock import (
    _option_fee_fact,
    _stock_fee_fact,
    assigned_stock_lot_to_position_lot,
    project_assigned_stock_lifecycle,
)


TZ = ZoneInfo("Asia/Shanghai")


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=TZ).timestamp() * 1000)


def _event(
    event_id: str,
    *,
    option_type: str,
    side: str,
    position_effect: str,
    at: str,
    price: float,
    strike: float,
    raw_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event_id": event_id,
        "event_type": "assignment" if (raw_payload or {}).get("close_type") == "assignment" else position_effect,
        "trade_time_ms": _ms(at),
        "broker": "富途",
        "account": "lx",
        "symbol": "NVDA",
        "option_type": option_type,
        "side": side,
        "position_effect": position_effect,
        "contracts": 1,
        "price": price,
        "strike": strike,
        "expiration_ymd": "2026-08-21",
        "currency": "USD",
        "multiplier": 100,
        "fees": 0,
        "raw_payload": raw_payload or {"fee_provenance": {"basis": "actual", "source": "test"}},
    }


def _base_projection(
    *,
    assigned_stock_events: list[dict[str, Any]] | None = None,
    quote: float | None = 102,
    quote_status: str | None = None,
    stock_holdings: list[dict[str, Any]] | None = None,
    extra_events: list[dict[str, Any]] | None = None,
    extra_option_lots: list[dict[str, Any]] | None = None,
    extra_allocations: list[dict[str, Any]] | None = None,
    assignment_payload: dict[str, Any] | None = None,
    stock_contracts: int = 1,
    month: str | None = None,
) -> dict[str, Any]:
    opened_at = _ms("2026-04-03T10:00:00")
    assigned_at = _ms("2026-05-01T10:00:00")
    assignment_currency = str(
        ((assignment_payload or {}).get("stock_settlement") or {}).get("currency")
        or "USD"
    ).upper()
    open_put = _event(
        "open-put",
        option_type="put",
        side="sell",
        position_effect="open",
        at="2026-04-03T10:00:00",
        price=2.5,
        strike=100,
    )
    assignment = _event(
        "assign-put",
        option_type="put",
        side="buy",
        position_effect="close",
        at="2026-05-01T10:00:00",
        price=0,
        strike=100,
        raw_payload=assignment_payload or {
            "close_type": "assignment",
            "fee_provenance": {"basis": "actual", "source": "test"},
            "stock_settlement": {
                "side": "buy",
                "shares": 100 * stock_contracts,
                "price": 100,
                "fees": 0,
                "fee_provenance": {"basis": "actual", "source": "test"},
            },
        },
    )
    open_put["contracts"] = stock_contracts
    assignment["contracts"] = stock_contracts
    open_put["currency"] = assignment_currency
    assignment["currency"] = assignment_currency
    trade_events = [open_put, assignment, *(extra_events or [])]
    option_lots = [
        {
            "record_id": "lot-put",
            "open_event_id": "open-put",
            "opened_at": opened_at,
            "account": "lx",
            "broker": "富途",
            "symbol": "NVDA",
            "option_type": "put",
            "position_side": "short",
            "currency": assignment_currency,
            "contracts": stock_contracts,
            "remaining": 0,
            "price": 2.5,
            "multiplier": 100,
            "strike": 100,
            "expiration_ymd": "2026-08-21",
        },
        *(extra_option_lots or []),
    ]
    allocations = [
        {
            "event_id": "assign-put",
            "open_event_id": "open-put",
            "source_record_id": "lot-put",
            "close_type": "assignment",
            "contracts_closed": stock_contracts,
            "realized_pnl_gross": 250 * stock_contracts,
            "realized_pnl_net": 250 * stock_contracts,
            "closed_at": assigned_at,
        },
        *(extra_allocations or []),
    ]
    quotes = [] if quote is None else [{"symbol": "NVDA", "spot": quote, "quote_time_ms": _ms("2026-06-30T16:00:00")}]
    if quotes and quote_status:
        quotes[0]["quote_status"] = quote_status
    return project_assigned_stock_lifecycle(
        trade_events,
        assignment_option_rows=allocations,
        option_open_lots=option_lots,
        assigned_stock_events=assigned_stock_events,
        quote_snapshots=quotes,
        stock_holdings=stock_holdings,
        account_norm="lx",
        broker_norm="富途",
        month=month,
        as_of_ms=_ms("2026-06-30T16:00:00"),
    )


def _sale_event() -> dict[str, Any]:
    """The partial-sale fixture; every call site used this exact dict."""
    return {
        "event_type": "sale",
        "stock_event_id": "sale-1",
        "target_stock_lot_id": "assigned-stock-assign-put",
        "account": "lx",
        "broker": "富途",
        "symbol": "NVDA",
        "side": "sell",
        "shares": 40,
        "price": 110,
        "currency": "USD",
        "fees": 2,
        "fee_provenance": {"basis": "actual", "source": "test"},
        "trade_time_ms": _ms("2026-06-15T10:00:00"),
    }


def _call_open(**overrides: Any) -> dict[str, Any]:
    """The long call open fixture; ``overrides`` adds the per-site extras."""
    event = _event(
        "open-call",
        option_type="call",
        side="sell",
        position_effect="open",
        at="2026-05-05T10:00:00",
        price=2,
        strike=110,
    )
    event.update(overrides)
    return event


def _call_option_lot(*, opened_at: int, **overrides: Any) -> dict[str, Any]:
    """The open call option lot; ``overrides`` adds the per-site valuation keys."""
    lot: dict[str, Any] = {
        "record_id": "lot-call",
        "open_event_id": "open-call",
        "opened_at": opened_at,
        "account": "lx",
        "broker": "富途",
        "symbol": "NVDA",
        "option_type": "call",
        "position_side": "short",
        "currency": "USD",
        "contracts": 1,
        "remaining": 1,
        "price": 2,
        "multiplier": 100,
        "strike": 110,
        "expiration_ymd": "2026-08-21",
        "unrealized_pnl_gross": 50,
    }
    lot.update(overrides)
    return lot


def test_projection_tracks_partial_sale_principal_basis_and_missing_quote() -> None:
    sale = _sale_event()

    marked = _base_projection(assigned_stock_events=[sale])
    missing = _base_projection(assigned_stock_events=[sale], quote=None)

    row = marked["assigned_stock_lots"][0]
    sale_row = marked["assigned_stock_sale_rows"][0]
    assert row["status"] == "partially_sold"
    assert row["shares_remaining"] == 60
    assert row["remaining_stock_principal_basis"] == 6000
    assert row["assigned_stock_unrealized_pnl_gross"] == 120
    assert sale_row["stock_principal_basis_sold"] == 4000
    assert sale_row["assigned_stock_realized_pnl"] == 398
    assert missing["assigned_stock_lots"][0]["assigned_stock_unrealized_pnl_gross"] is None
    assert missing["assigned_stock_review_rows"][0]["status"] == "missing_quote"


@pytest.mark.parametrize("month, expected_count", [(None, 1), ("2026-05", 1), ("2026-07", 0)])
def test_assigned_stock_list_mutation_preserves_lifecycle_lists(month, expected_count) -> None:
    result = _base_projection(month=month)
    assigned = result["assigned_stock_lots"]
    lifecycle = result["assignment_lifecycle_rows"]
    efficiency = result["lifecycle_efficiency_rows"]
    assert assigned == lifecycle == efficiency
    assert len(assigned) == expected_count
    assert assigned is not lifecycle
    assert lifecycle is efficiency
    if assigned:
        assert assigned[0] is lifecycle[0]
        assigned[0]["mutation_probe"] = True
        assert lifecycle[0]["mutation_probe"] is True
    assigned.clear()
    assert len(lifecycle) == len(efficiency) == expected_count
    assigned.append({"mutation_probe": "list-only"})
    assert len(lifecycle) == len(efficiency) == expected_count


def test_projection_emits_stock_position_lots_as_first_class() -> None:
    result = _base_projection()
    lots = result["stock_position_lots"]
    assert len(lots) == 1
    lot = lots[0]
    assert lot["lot_id"] == "assigned-stock-assign-put"
    assert lot["asset_type"] == "stock"
    # §7.3/§7.4: share quantities and amounts serialize as decimal strings.
    assert lot["shares_opened"] == "100"
    assert lot["shares_open"] == "100"
    assert lot["shares_closed"] == "0"
    assert lot["cost_basis_total"] == "10000"
    assert lot["contracts_opened"] == 0
    assert lot["premium_open"] == "0"
    assert lot["multiplier"] == 0.0
    key = lot["contract_key"]
    assert key["asset_type"] == "stock"
    assert key["option_type"] == ""
    assert key["strike"] == "0"
    assert key["expiration_ymd"] == ""
    # §9.2 step 3: the aggregation key lives on the lot, not on the contract key.
    assert lot["position_side"] == "long"
    assert lot["position_key"] == (
        f"{key['broker']}|{key['account']}|{key['underlying_symbol']}|stock|long"
    )


def test_stock_position_lot_tracks_partial_sale_state() -> None:
    sale = _sale_event()
    result = _base_projection(assigned_stock_events=[sale])
    lot = result["stock_position_lots"][0]
    # §7.3/§7.4: share quantities and amounts serialize as decimal strings.
    assert lot["shares_opened"] == "100"
    assert lot["shares_open"] == "60"
    assert lot["shares_closed"] == "40"
    assert lot["status"] == "open"
    assert lot["close_event_ids"] == ["sale-1"]
    assert lot["last_event_id"] == "sale-1"
    # §7.4: authority-layer amounts serialize as decimal strings.
    assert lot["realized_pnl"] == "398"


def test_stock_lot_to_position_lot_bridge_roundtrips_identity() -> None:
    lot = assigned_stock_lot_to_position_lot(
        {
            "stock_lot_id": "assigned-stock-evt",
            "source_assignment_event_id": "evt",
            "broker": "富途",
            "account": "lx",
            "symbol": "NVDA",
            "currency": "USD",
            "assigned_at_ms": 1_700_000_000_000,
            "shares_opened": 100,
            "shares_remaining": 100,
            "shares_sold": 0,
            "stock_cost_basis_total": 10_000.0,
            "assigned_stock_realized_pnl": 0.0,
            "sale_event_ids": [],
        }
    )
    assert lot.asset_type == "stock"
    assert lot.lot_id == "assigned-stock-evt"
    assert lot.open_event_id == "evt"
    assert lot.position_side == "long"
    assert lot.position_key == "富途|lx|NVDA|stock|long"
    assert lot.shares_opened == 100.0
    assert lot.cost_basis_total == 10_000.0
    # §7.4: the bridge yields the authority-layer ``PositionLot``, whose money
    # fields are ``Decimal``. Both values above are binary-exact, so ``==`` alone
    # is also satisfied by a ``float`` field and proves nothing about the type.
    assert isinstance(lot.shares_opened, Decimal)
    assert isinstance(lot.cost_basis_total, Decimal)
    assert isinstance(lot.realized_pnl, Decimal)


def test_stock_lot_bridge_applies_money_quantum_to_authority_amounts() -> None:
    lot = assigned_stock_lot_to_position_lot(
        {
            "stock_lot_id": "assigned-stock-evt",
            "source_assignment_event_id": "evt",
            "broker": "富途",
            "account": "lx",
            "symbol": "NVDA",
            "currency": "USD",
            "assigned_at_ms": 1_700_000_000_000,
            "shares_opened": 100,
            "shares_remaining": 100,
            "shares_sold": 0,
            # §7.4 decimal text, deliberately carrying more places than the quantum.
            "stock_cost_basis_total": "10000.12345678",
            "assigned_stock_realized_pnl": "1.0000005",
            "sale_event_ids": [],
        }
    )
    # §7.4 gives money one rule: ``MONEY_QUANTUM``, ROUND_HALF_UP. The bridge is the
    # only place it can be applied on this path -- ``PositionLot.from_stock_settlement``
    # runs ``to_decimal`` alone, so an unquantized basis would reach the authority.
    assert lot.cost_basis_total == Decimal("10000.123457")
    # ``1.0000005`` sits exactly on the 6th-place boundary, so ROUND_HALF_UP carries.
    assert lot.realized_pnl == Decimal("1.000001")


def test_projection_publishes_assigned_stock_authority_money_as_decimal_text() -> None:
    # §7.4: ``stock_cost_basis_total`` and ``assigned_stock_realized_pnl`` are the
    # two keys §4.3.3 maps onto the authority ``cost_basis_total`` / ``realized_pnl``
    # (the other assigned-stock amounts are wheel-projection-only). The bridge reads
    # them back into ``Decimal``, so the lifecycle must hand over decimal text.
    opened = _base_projection()["assigned_stock_lots"][0]
    assert opened["stock_cost_basis_total"] == "10000"
    assert opened["assigned_stock_realized_pnl"] == "0"

    sale = _sale_event()
    sold = _base_projection(assigned_stock_events=[sale])["assigned_stock_lots"][0]
    assert sold["assigned_stock_realized_pnl"] == "398"


def test_projection_rejects_assignment_or_exercise_stock_side_mismatch() -> None:
    unsupported = _event(
        "exercise-call",
        option_type="call",
        side="sell",
        position_effect="close",
        at="2026-05-01T10:00:00",
        price=0,
        strike=110,
        raw_payload={
            "close_type": "exercise",
            "stock_settlement": {"side": "sell", "shares": 100, "price": 110},
        },
    )

    report = project_assigned_stock_lifecycle(
        [unsupported],
        assignment_option_rows=[],
        option_open_lots=[],
        assigned_stock_events=[],
        account_norm="lx",
        broker_norm="富途",
        month=None,
        as_of_ms=_ms("2026-05-02T10:00:00"),
    )

    assert report["assigned_stock_lots"] == []
    assert report["assigned_stock_review_rows"][0]["status"] == "missing_stock_settlement"


def test_covered_call_prefers_explicit_link_and_attributes_open_unrealized_once() -> None:
    opened_at = _ms("2026-05-05T10:00:00")
    call_open = _call_open(
        raw_payload={
            "fee_provenance": {"basis": "actual", "source": "test"},
            "stock_lot_id": "assigned-stock-assign-put",
        }
    )
    report = _base_projection(
        extra_events=[call_open],
        extra_option_lots=[
            _call_option_lot(
                opened_at=opened_at,
                valuation_status="selected",
                valuation_evidence_fact_id="call-mark",
            )
        ],
    )

    row = report["assigned_stock_lots"][0]
    assert row["covered_call_pnl"] == 50
    assert row["covered_call_realized_pnl"] == 0
    assert row["covered_call_unrealized_pnl"] == 50
    assert row["covered_call_allocation_status"] == "explicit"
    assert row["covered_call_allocation_quality"] == "exact"
    assert row["covered_call_evidence_fact_ids"] == ["call-mark"]
    assert report["covered_call_allocations"] == [
        {
            "open_event_id": "open-call",
            "stock_lot_id": "assigned-stock-assign-put",
            "account": "lx",
            "broker": "富途",
            "symbol": "NVDA",
            "currency": "USD",
            "shares": 100,
            "start_at_ms": opened_at,
            "end_at_ms": _ms("2026-06-30T16:00:00") + 1,
            "allocation_status": "explicit",
            "linkage_basis": "stock_lot_id",
        }
    ]


def test_covered_call_without_linkage_identity_fails_closed() -> None:
    opened_at = _ms("2026-05-05T10:00:00")
    call_open = _call_open()
    call_lot = _call_option_lot(opened_at=opened_at)

    unbound = _base_projection(extra_events=[call_open], extra_option_lots=[call_lot])
    mixed = _base_projection(
        extra_events=[call_open],
        extra_option_lots=[call_lot],
        stock_holdings=[{"account": "lx", "broker": "富途", "symbol": "NVDA", "shares": 200}],
    )

    for report in (unbound, mixed):
        assert report["assigned_stock_lots"][0]["covered_call_pnl"] == 0
        assert report["covered_call_allocations"] == []
        assert any(
            row["status"] == "covered_call_unallocated"
            for row in report["assigned_stock_review_rows"]
        )


def test_covered_call_fails_closed_when_assigned_shares_are_sold_before_call_end() -> None:
    opened_at = _ms("2026-05-05T10:00:00")
    call_open = _call_open()
    sale = {
        "event_type": "sale",
        "stock_event_id": "sale-before-call-end",
        "target_stock_lot_id": "assigned-stock-assign-put",
        "account": "lx",
        "broker": "富途",
        "symbol": "NVDA",
        "side": "sell",
        "shares": 100,
        "price": 105,
        "currency": "USD",
        "fees": 0,
        "fee_provenance": {"basis": "actual", "source": "test"},
        "trade_time_ms": _ms("2026-05-20T10:00:00"),
    }
    report = _base_projection(
        assigned_stock_events=[sale],
        extra_events=[call_open],
        extra_option_lots=[
            _call_option_lot(opened_at=opened_at)
        ],
    )

    assert report["assigned_stock_lots"][0]["covered_call_pnl"] == 0
    assert any(row["status"] == "covered_call_unallocated" for row in report["assigned_stock_review_rows"])


def test_hk_assignment_stock_fee_fails_closed_and_suppresses_net_outputs() -> None:
    fee_fact = _stock_fee_fact(
        {
            "broker": "富途",
            "currency": "HKD",
            "shares": 100,
            "price": 400,
            "contracts": 1,
        },
        component="assignment_stock_fee",
        transaction_kind="assignment",
    )
    assert fee_fact["basis"] == "missing"
    assert fee_fact["reason"] == "zero/absent fee has no provenance"

    report = _base_projection(
        assignment_payload={
            "close_type": "assignment",
            "fee_provenance": {"basis": "actual", "source": "test"},
            "stock_settlement": {
                "side": "buy",
                "shares": 100,
                "price": 400,
                "currency": "HKD",
            },
        }
    )
    row = report["assigned_stock_lots"][0]
    assert "assignment_stock_fee" in row["fee_missing_components"]
    assert row["lifecycle_pnl_net"] is None
    assert row["annualized_capital_efficiency"] is None
    summary = report["lifecycle_efficiency_summary"][0]
    assert summary["lifecycle_pnl_net"] is None
    assert summary["annualized_capital_efficiency"] is None


def test_hk_assignment_projection_rejects_unvalidated_fee_plan_payload() -> None:
    row = _base_projection(
        assignment_payload={
            "close_type": "assignment",
            "fee_provenance": {"basis": "actual", "source": "test"},
            "account_fee_plan": {
                "commission_free": False,
                "platform_fee": 15.0,
                "fee_plan_ref": "futu_hk_standard_fixed",
            },
            "stock_settlement": {
                "side": "buy",
                "shares": 100,
                "price": 450,
                "currency": "HKD",
            },
        }
    )["assigned_stock_lots"][0]

    assignment_fee = next(
        fact for fact in row["fee_evidence"] if fact["component"] == "assignment_stock_fee"
    )
    assert assignment_fee["basis"] == "missing"
    assert assignment_fee["reason"] == "zero/absent fee has no provenance"
    assert "fee_plan_ref" not in assignment_fee
    assert row["lifecycle_pnl_net"] is None
    assert row["annualized_capital_efficiency"] is None


def test_hk_assignment_fee_rejects_lossy_raw_numeric_inputs() -> None:
    for field, value in (
        ("shares", True),
        ("shares", 100.5),
        ("price", float("nan")),
        ("contracts", True),
        ("contracts", 1.5),
    ):
        inputs = {
            "broker": "富途",
            "currency": "HKD",
            "shares": 100,
            "price": 450,
            "contracts": 1,
        }
        inputs[field] = value
        fact = _stock_fee_fact(
            inputs,
            component="assignment_stock_fee",
            transaction_kind="assignment",
        )
        assert fact["basis"] == "missing"
        assert fact["reason"] == "zero/absent fee has no provenance"


def test_hk_assignment_actual_fee_precedes_terminal_estimate() -> None:
    fact = _stock_fee_fact(
        {
            "broker": "富途",
            "currency": "HKD",
            "shares": 100,
            "price": 450,
            "contracts": 1,
            "fees": 12.5,
            "fee_provenance": {"basis": "actual", "source": "broker_receipt"},
        },
        component="assignment_stock_fee",
        transaction_kind="assignment",
    )
    assert fact == {
        "component": "assignment_stock_fee",
        "basis": "actual",
        "amount": 12.5,
        "source": "broker_receipt",
        "reason": None,
    }


def test_hk_expired_worthless_option_leg_requires_persisted_fee_evidence() -> None:
    fact = _option_fee_fact(
        {
            "event_type": "expire_auto_close",
            "currency": "HKD",
            "price": 0,
            "contracts": 1,
            "multiplier": 100,
        },
        component="put_expired_option_fee",
    )
    assert fact["basis"] == "missing"
    assert fact["amount"] == 0.0
    assert fact["reason"] == "canonical_option_fee_evidence_unavailable"


@pytest.mark.parametrize("reuse", [False, True], ids=["sell-released-shares", "reuse-for-call"])
@pytest.mark.parametrize("delay_ms", [0, 1], ids=["same-instant", "later"])
def test_partial_call_close_releases_only_closed_coverage(reuse: bool, delay_ms: int) -> None:
    opened_at = _ms("2026-05-05T10:00:00")
    closed_at = _ms("2026-05-20T10:00:00")
    cutoff = _ms("2026-06-30T16:00:00")
    lot_id = "assigned-stock-assign-put"
    call = _event(
        "call-a", option_type="call", side="sell", position_effect="open",
        at="2026-05-05T10:00:00", price=2, strike=110,
        raw_payload={"stock_lot_id": lot_id, "fee_provenance": {"basis": "actual", "source": "test"}},
    )
    call.update(contracts=2, fees=2)
    close = _event(
        "close-a", option_type="call", side="buy", position_effect="close",
        at="2026-05-20T10:00:00", price=1, strike=110,
    )
    close["fees"] = 1
    lot = {
        "record_id": "lot-call-a", "open_event_id": "call-a", "opened_at": opened_at,
        "account": "lx", "broker": "富途", "symbol": "NVDA", "option_type": "call",
        "position_side": "short", "currency": "USD", "contracts": 2, "remaining": 1,
        "price": 2, "multiplier": 100, "strike": 110, "expiration_ymd": "2026-08-21",
        "unrealized_pnl_gross": 25,
    }
    events, lots, sales = [call, close], [lot], []
    if reuse:
        next_call = dict(call, event_id="call-b", trade_time_ms=closed_at + delay_ms, contracts=1, fees=1)
        events.append(next_call)
        lots.append(dict(lot, record_id="lot-call-b", open_event_id="call-b",
                         opened_at=closed_at + delay_ms, contracts=1, unrealized_pnl_gross=5))
    else:
        sales.append({
            "event_type": "sale", "stock_event_id": "sale-released", "target_stock_lot_id": lot_id,
            "account": "lx", "broker": "富途", "symbol": "NVDA", "currency": "USD",
            "side": "sell", "shares": 100, "price": 105, "fees": 0,
            "fee_provenance": {"basis": "actual", "source": "test"}, "trade_time_ms": closed_at + delay_ms,
        })
    for event in events:
        event.update(
            event_time_ms=event["trade_time_ms"], source="test",
            contract_key={
                "broker": "富途", "account": "lx", "underlying_symbol": "NVDA",
                "option_type": "call", "position_side": "short", "strike": 110,
                "expiration_ymd": "2026-08-21",
            },
        )
    report = _base_projection(
        stock_contracts=2, extra_events=events, extra_option_lots=lots, assigned_stock_events=sales,
        extra_allocations=[{
            "event_id": "close-a", "open_event_id": "call-a", "source_record_id": "lot-call-a",
            "close_type": "BUY_BACK", "contracts_closed": 1, "realized_pnl_gross": 100,
            "realized_pnl_net": 99, "closed_at": closed_at,
        }],
    )
    assert not any(row["status"] == "covered_call_unallocated" for row in report["assigned_stock_review_rows"])
    allocations = report["covered_call_allocations"]
    assert [(row["shares"], row["end_at_ms"]) for row in allocations if row["open_event_id"] == "call-a"] == [
        (100, closed_at), (100, cutoff + 1),
    ]
    assert sum(row["shares"] for row in allocations if row["start_at_ms"] <= cutoff < row["end_at_ms"]) == (200 if reuse else 100)
    stock = report["assigned_stock_lots"][0]
    assert stock["shares_remaining"] == (200 if reuse else 100)
    assert stock["covered_call_pnl"] == (130 if reuse else 125)
    assert stock["covered_call_realized_pnl"] == 100
    assert stock["fees_used"] == (4 if reuse else 3)


def test_failed_partial_call_allocation_does_not_publish_earlier_interval(monkeypatch) -> None:
    from domain.domain import assigned_stock

    fee_event_ids = []
    active_event_reads = []
    active_trade_events = assigned_stock._active_trade_events

    def record_fee(event, *, component):
        if component.startswith("covered_call_"):
            fee_event_ids.append(event["event_id"])
        return _option_fee_fact(event, component=component)

    def count_active_events(events):
        active_event_reads.append(len(events))
        return active_trade_events(events)

    monkeypatch.setattr(assigned_stock, "_option_fee_fact", record_fee)
    monkeypatch.setattr(assigned_stock, "_active_trade_events", count_active_events)
    call = _event(
        "call-a", option_type="call", side="sell", position_effect="open",
        at="2026-05-05T10:00:00", price=2, strike=110,
        raw_payload={"stock_lot_id": "assigned-stock-assign-put", "fee_provenance": {"basis": "actual", "source": "test"}},
    )
    call["contracts"] = 2
    lot = {
        "record_id": "lot-a", "open_event_id": "call-a", "opened_at": call["trade_time_ms"],
        "account": "lx", "broker": "富途", "symbol": "NVDA", "option_type": "call",
        "position_side": "short", "currency": "USD", "contracts": 2, "remaining": 1,
        "price": 2, "multiplier": 100, "strike": 110, "unrealized_pnl_gross": 50,
    }
    next_call = dict(call, event_id="call-b", contracts=1, trade_time_ms=call["trade_time_ms"] + 1)
    next_lot = dict(lot, record_id="lot-b", open_event_id="call-b", contracts=1, opened_at=next_call["trade_time_ms"])
    report = _base_projection(
        extra_events=[call, next_call], extra_option_lots=[lot, next_lot],
        extra_allocations=[{
            "event_id": "close-a", "open_event_id": "call-a", "source_record_id": "lot-a",
            "close_type": "BUY_BACK", "contracts_closed": 1, "closed_at": _ms("2026-05-20T10:00:00"),
            "realized_pnl_gross": 100, "realized_pnl_net": 100,
        }],
    )
    assert {row["open_event_id"] for row in report["covered_call_allocations"]} == {"call-b"}
    assert fee_event_ids == ["call-b"]
    assert len(active_event_reads) == 1
    assert report["assigned_stock_lots"][0]["covered_call_pnl"] == 50
    assert [row["event_id"] for row in report["assigned_stock_review_rows"] if row["status"] == "covered_call_unallocated"] == ["call-a"]


def test_assignment_cost_uses_decimal_settlement_price_before_rounding() -> None:
    report = _base_projection(assignment_payload={
        "close_type": "assignment",
        "fee_provenance": {"basis": "actual", "source": "test"},
        "stock_settlement": {
            "side": "buy", "shares": 100, "price": "100.00000000499999999",
            "fees": 0, "fee_provenance": {"basis": "actual", "source": "test"},
        },
    })
    lot = report["assigned_stock_lots"][0]
    assert lot["stock_cost_basis_total"] == "10000"
    assert assigned_stock_lot_to_position_lot(lot).cost_basis_total == Decimal("10000")


def test_legacy_assigned_stock_view_preserves_closed_market_price_status():
    row = _base_projection(quote=102, quote_status='closed_market_carry')['assigned_stock_lots'][0]
    assert row['quote_status'] == 'closed_market_carry'
    assert row['assigned_stock_unrealized_pnl'] is not None


def _blank_assigned_lot(
    lot_id: str,
    *,
    assigned_at_ms: int = 1_000,
    shares_opened: int = 200,
    group_id: str = "grp-1",
    sales: list[dict] | None = None,
) -> dict:
    return {
        "stock_lot_id": lot_id,
        "account": "lx",
        "broker": "富途",
        "symbol": "NVDA",
        "currency": "USD",
        "assigned_at_ms": assigned_at_ms,
        "shares_opened": shares_opened,
        "strategy_group_id": group_id,
        "_sale_rows": list(sales or []),
        "_covered_call_pnl": 0.0,
        "_covered_call_realized_pnl": 0.0,
        "_covered_call_unrealized_pnl": 0.0,
        "_covered_call_fee_facts": [],
        "_covered_call_statuses": set(),
        "_covered_call_complete": True,
        "_covered_call_evidence_fact_ids": set(),
    }


def _canonical_call_event(
    event_id: str,
    *,
    event_type: str = "open",
    event_time_ms: int = 2_000,
    contracts: int = 1,
    fees: float = 0.0,
    raw_payload: dict | None = None,
) -> dict:
    from domain.domain.ledger import ContractKey, TradeEvent

    payload = {"fee_provenance": {"basis": "actual", "source": "test"}, **dict(raw_payload or {})}
    return TradeEvent(
        event_id=event_id,
        event_type=event_type,
        event_time_ms=event_time_ms,
        contract_key=ContractKey(
            broker="富途",
            account="lx",
            underlying_symbol="NVDA",
            option_type="call",
            strike=Decimal("120"),
            expiration_ymd="2026-06-19",
        ),
        contracts=contracts,
        price=Decimal("2.0"),
        currency="USD",
        source="test",
        multiplier=100,
        fees=Decimal(str(fees)),
        raw_payload=payload,
    ).to_dict()


def test_attribute_covered_calls_rolls_back_atomically_when_later_segment_exceeds_capacity() -> None:
    from domain.domain.assigned_stock import _attribute_covered_calls

    lot = _blank_assigned_lot(
        "lot-rollback",
        shares_opened=200,
        sales=[{"event_at": 5_000, "shares": 150}],
    )
    lots_by_id = {"lot-rollback": lot}
    events = {
        "open-fail": _canonical_call_event("open-fail", contracts=2, fees=5.0, raw_payload={"source_stock_lot_id": "lot-rollback"}),
        "close-seg1": _canonical_call_event("close-seg1", event_type="close", event_time_ms=4_000, contracts=1, fees=2.0),
        "open-after": _canonical_call_event("open-after", event_time_ms=2_100, contracts=2, fees=1.0, raw_payload={"source_stock_lot_id": "lot-rollback"}),
    }
    option_open_lots = [
        # Segment 1 (2000..4000, 100 shares) fits, segment 2 (2000..10001, 100 shares) fails after sale at 5000.
        {
            "open_event_id": "open-fail", "account": "lx", "broker": "富途", "symbol": "NVDA",
            "option_type": "call", "position_side": "short", "opened_at": 2_000,
            "contracts": 2, "remaining": 1, "multiplier": 100, "unrealized_pnl_gross": 25.0,
        },
        # Later call needing 200 shares during 2100..4000 proves failed call left zero residual reservation.
        {
            "open_event_id": "open-after", "account": "lx", "broker": "富途", "symbol": "NVDA",
            "option_type": "call", "position_side": "short", "opened_at": 2_100,
            "contracts": 2, "remaining": 0, "multiplier": 100,
        },
    ]
    realized_rows = [
        {"open_event_id": "open-fail", "event_id": "close-seg1", "closed_at": 4_000, "contracts_closed": 1, "realized_pnl_gross": 100.0},
        {"open_event_id": "open-after", "event_id": "close-after", "closed_at": 4_000, "contracts_closed": 2, "realized_pnl_gross": 60.0},
    ]
    review_rows: list[dict] = []
    allocation_rows: list[dict] = []
    _attribute_covered_calls(
        lots_by_id,
        event_by_id=events,
        option_open_lots=option_open_lots,
        assignment_option_rows=realized_rows,
        as_of_ms=10_000,
        review_rows=review_rows,
        allocation_rows=allocation_rows,
    )

    assert [row["open_event_id"] for row in allocation_rows] == ["open-after"]
    assert lot["_covered_call_pnl"] == 60.0
    assert lot["_covered_call_realized_pnl"] == 60.0
    assert lot["_covered_call_unrealized_pnl"] == 0.0
    assert [(fact["basis"], fact["amount"]) for fact in lot["_covered_call_fee_facts"]] == [
        ("actual", 1.0),
        ("missing", 0.0),
    ]
    assert [row["event_id"] for row in review_rows] == ["open-fail"]
    assert review_rows[0]["status"] == "covered_call_unallocated"


def test_attribute_covered_calls_preserves_linkage_rules_fee_scaling_and_missing_unrealized() -> None:
    from domain.domain.assigned_stock import _attribute_covered_calls

    lot_a = _blank_assigned_lot("lot-a", assigned_at_ms=1_000, shares_opened=100, group_id="dup")
    lot_b = _blank_assigned_lot("lot-b", assigned_at_ms=1_100, shares_opened=200, group_id="dup")
    lots_by_id = {"lot-a": lot_a, "lot-b": lot_b}
    events = {
        "c-missing-link": {"event_id": "c-missing-link", "raw_payload": {}},
        "c-non-unique": {"event_id": "c-non-unique", "raw_payload": {"strategy_group_id": "dup"}},
        "c-explicit-open": _canonical_call_event(
            "c-explicit-open", event_time_ms=2_002, contracts=2, fees=4.0,
            raw_payload={"source_stock_lot_id": "lot-b", "strategy_group_id": "dup"},
        ),
        "c-same-time-close": _canonical_call_event(
            "c-same-time-close", event_type="close", event_time_ms=2_002, contracts=2, fees=6.0,
        ),
        "c-explicit-miss": {"event_id": "c-explicit-miss", "raw_payload": {"source_stock_lot_id": "unknown-lot"}},
        "c-silent-skip": {"event_id": "c-silent-skip", "raw_payload": {}},
    }
    option_open_lots = [
        {
            "open_event_id": "c-missing-link", "account": "lx", "broker": "富途", "symbol": "NVDA",
            "option_type": "call", "position_side": "short", "opened_at": 2_000, "contracts": 1, "remaining": 1, "multiplier": 100,
        },
        {
            "open_event_id": "c-non-unique", "account": "lx", "broker": "富途", "symbol": "NVDA",
            "option_type": "call", "position_side": "short", "opened_at": 2_001, "contracts": 1, "remaining": 1, "multiplier": 100,
        },
        {
            "open_event_id": "c-explicit-open", "account": "lx", "broker": "富途", "symbol": "NVDA",
            "option_type": "call", "position_side": "short", "opened_at": 2_002, "contracts": 2, "remaining": 1,
            "multiplier": 100, "unrealized_pnl_gross": None, "valuation_status": "stale",
        },
        {
            "open_event_id": "c-explicit-miss", "account": "lx", "broker": "富途", "symbol": "AAPL",
            "option_type": "call", "position_side": "short", "opened_at": 2_003, "contracts": 1, "remaining": 1, "multiplier": 100,
        },
        {
            "open_event_id": "c-silent-skip", "account": "lx", "broker": "富途", "symbol": "AAPL",
            "option_type": "call", "position_side": "short", "opened_at": 2_004, "contracts": 1, "remaining": 1, "multiplier": 100,
        },
    ]
    realized_rows = [
        # Closed at exact opening timestamp -> contributes PnL & scaled fee, no reservation interval emitted.
        {"open_event_id": "c-explicit-open", "event_id": "c-same-time-close", "closed_at": 2_002, "contracts_closed": 1, "realized_pnl_gross": 30.0},
    ]
    review_rows: list[dict] = []
    allocation_rows: list[dict] = []
    _attribute_covered_calls(
        lots_by_id,
        event_by_id=events,
        option_open_lots=option_open_lots,
        assignment_option_rows=realized_rows,
        as_of_ms=10_000,
        review_rows=review_rows,
        allocation_rows=allocation_rows,
    )

    assert allocation_rows == [
        {
            "open_event_id": "c-explicit-open",
            "stock_lot_id": "lot-b",
            "account": "lx",
            "broker": "富途",
            "symbol": "NVDA",
            "currency": "USD",
            "shares": 100,
            "start_at_ms": 2_002,
            "end_at_ms": 10_001,
            "allocation_status": "explicit",
            "linkage_basis": "stock_lot_id",
        }
    ]
    assert lot_b["_covered_call_realized_pnl"] == 30.0
    assert lot_b["_covered_call_complete"] is False
    assert [fact["amount"] for fact in lot_b["_covered_call_fee_facts"]] == [4.0, 3.0]
    assert [(row["event_id"], row["status"]) for row in review_rows] == [
        ("c-missing-link", "covered_call_unallocated"),
        ("c-non-unique", "covered_call_unallocated"),
        ("c-explicit-open", "covered_call_unrealized_missing"),
        ("c-explicit-miss", "covered_call_unallocated"),
    ]
    assert review_rows[0]["details"] == {"required_shares": 100}
    assert review_rows[1]["details"] == {"candidate_count": 2}
    assert review_rows[2]["details"] == {"valuation_status": "stale"}
    assert review_rows[3]["details"] == {"candidate_count": 0}


def test_attribute_covered_calls_rejects_mismatched_close_quantities_and_times_and_handles_full_same_time_close() -> None:
    from domain.domain.assigned_stock import _attribute_covered_calls

    lot = _blank_assigned_lot("lot-time", shares_opened=100)
    lots_by_id = {"lot-time": lot}
    events = {
        "c-bad-qty": _canonical_call_event("c-bad-qty", event_time_ms=2_000, contracts=2, raw_payload={"source_stock_lot_id": "lot-time"}),
        "c-early-close": _canonical_call_event("c-early-close", event_time_ms=2_000, contracts=1, raw_payload={"source_stock_lot_id": "lot-time"}),
        "c-after-asof": _canonical_call_event("c-after-asof", event_time_ms=2_000, contracts=1, raw_payload={"source_stock_lot_id": "lot-time"}),
        "c-same-instant": _canonical_call_event("c-same-instant", event_time_ms=2_000, contracts=1, fees=1.5, raw_payload={"source_stock_lot_id": "lot-time"}),
        "close-same": _canonical_call_event("close-same", event_type="close", event_time_ms=2_000, contracts=1, fees=0.5),
    }
    option_open_lots = [
        {"open_event_id": "c-bad-qty", "account": "lx", "broker": "富途", "symbol": "NVDA", "option_type": "call", "position_side": "short", "opened_at": 2_000, "contracts": 2, "remaining": 1, "multiplier": 100},
        {"open_event_id": "c-early-close", "account": "lx", "broker": "富途", "symbol": "NVDA", "option_type": "call", "position_side": "short", "opened_at": 2_000, "contracts": 1, "remaining": 0, "multiplier": 100},
        {"open_event_id": "c-after-asof", "account": "lx", "broker": "富途", "symbol": "NVDA", "option_type": "call", "position_side": "short", "opened_at": 2_000, "contracts": 1, "remaining": 0, "multiplier": 100},
        {"open_event_id": "c-same-instant", "account": "lx", "broker": "富途", "symbol": "NVDA", "option_type": "call", "position_side": "short", "opened_at": 2_000, "contracts": 1, "remaining": 0, "multiplier": 100},
    ]
    realized_rows = [
        {"open_event_id": "c-early-close", "event_id": "cl-1", "closed_at": 1_500, "contracts_closed": 1, "realized_pnl_gross": 10.0},
        {"open_event_id": "c-after-asof", "event_id": "cl-2", "closed_at": 10_500, "contracts_closed": 1, "realized_pnl_gross": 10.0},
        {"open_event_id": "c-same-instant", "event_id": "close-same", "closed_at": 2_000, "contracts_closed": 1, "realized_pnl_gross": 45.0},
    ]
    review_rows: list[dict] = []
    allocation_rows: list[dict] = []
    _attribute_covered_calls(
        lots_by_id,
        event_by_id=events,
        option_open_lots=option_open_lots,
        assignment_option_rows=realized_rows,
        as_of_ms=10_000,
        review_rows=review_rows,
        allocation_rows=allocation_rows,
    )

    assert allocation_rows == []
    assert lot["_covered_call_pnl"] == 45.0
    assert lot["_covered_call_complete"] is True
    assert [fact["amount"] for fact in lot["_covered_call_fee_facts"]] == [1.5, 0.5]
    assert [(row["event_id"], row["message"]) for row in review_rows] == [
        ("c-after-asof", "covered call close quantities or times do not match its opening"),
        ("c-bad-qty", "covered call close quantities or times do not match its opening"),
        ("c-early-close", "covered call close quantities or times do not match its opening"),
    ]
