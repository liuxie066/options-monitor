from __future__ import annotations

from tests.cash_evidence_helpers import cash_portfolio

from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

import pytest


from domain.domain.expiration_dates import expiration_market_date
from src.application.ledger.api import RiskPositionView, position_lot_risk_view, position_lot_snapshot
from src.application.ledger.read_model import (
    list_open_short_assignment_rows,
    load_position_lot_records,
    list_position_rows,
)
from src.application.positions.context_builder import (
    build_context,
    build_shared_context,
    validate_option_positions_context_account,
)


def _lot(**overrides: object) -> dict:
    """A position-lot record with the common short-option field defaults.

    ``record_id`` selects the record id; every other keyword replaces the
    matching field verbatim.
    """
    record_id = overrides.pop("record_id", "rec_1")
    return {
        "record_id": record_id,
        "fields": {
            "broker": "富途",
            "account": "lx",
            "symbol": "NVDA",
            "status": "open",
            "side": "short",
            "option_type": "put",
            "contracts": 1,
            "contracts_open": 1,
            **overrides,
        },
    }


def test_raw_option_context_validator_accepts_explicit_trusted_empty_slice() -> None:
    validate_option_positions_context_account(
        {
            "filters": {"broker": "富途", "account": "lx"},
            "open_positions_min": [],
        },
        account="lx",
        broker="富途",
    )


@pytest.mark.parametrize(
    "context",
    [
        {"filters": {"broker": "富途"}, "open_positions_min": []},
        {
            "filters": {"broker": "富途", "account": "sy"},
            "open_positions_min": [],
        },
        {
            "filters": {"broker": "富途", "account": "lx"},
            "open_positions_min": [{"record_id": "missing-account"}],
        },
        {
            "filters": {"broker": "富途", "account": "lx"},
            "open_positions_min": [
                {"record_id": "foreign", "account": "sy"}
            ],
        },
    ],
)
def test_raw_option_context_validator_rejects_missing_or_foreign_account(
    context: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="account"):
        validate_option_positions_context_account(
            context,
            account="lx",
            broker="富途",
        )


def test_build_context_preserves_record_id_without_position_key() -> None:
    records = [_lot(broker="富途证券（香港）", account="LX", status="OPEN", side="Sell To Open", option_type="认沽",
                    cash_secured_amount=1000, currency="美元", premium=1.23)]

    ctx = build_context(records, broker="富途", account="lx", rates={"USDCNY": 7.2})

    assert ctx["open_positions_min"][0]["lot_id"] == "rec_1"
    assert ctx["open_positions_min"][0]["position_key"] is None
    assert ctx["open_positions_min"][0]["broker"] == "富途"
    assert ctx["open_positions_min"][0]["account"] == "lx"
    assert ctx["open_positions_min"][0]["option_type"] == "put"
    assert ctx["open_positions_min"][0]["side"] == "short"
    assert ctx["open_positions_min"][0]["currency"] == "USD"
    assert ctx["open_positions_min"][0]["premium"] == 1.23
    assert ctx["open_positions_min"][0]["expiration_ymd"] is None
    assert ctx["open_positions_min"][0]["days_to_expiration"] is None
    assert ctx["open_positions_min"][0]["source_stock_lot_id"] is None
    validate_option_positions_context_account(
        ctx,
        account="lx",
        broker="富途",
    )


def test_position_lot_risk_view_is_typed_context_read_model() -> None:
    record = {
        "record_id": "rec_1",
        "fields": {
            "broker": "富途",
            "account": "LX",
            "symbol": "700.HK",
            "status": "open",
            "side": "short",
            "option_type": "put",
            "contracts": 1,
            "contracts_open": 1,
            "cash_secured_amount": 1000,
            "currency": "HKD",
        },
    }

    snapshot = position_lot_snapshot(record)
    view = position_lot_risk_view(record)

    assert snapshot.lot_id == "rec_1"
    assert isinstance(view, RiskPositionView)
    assert view.as_shadow_record() == {"lot_id": "rec_1", "fields": snapshot.fields}
    assert view.as_open_position_min(as_of_date=datetime(2026, 5, 1).date())["symbol"] == "0700.HK"


def test_build_context_preserves_strategy_metadata_for_close_advice() -> None:
    records = [_lot(account="sy", symbol="9992.HK", currency="HKD", strike=167.5, multiplier=200, premium=6.38,
                    strategy="yield_enhancement", leg_role="sell_put",
                    yield_enhancement_mode="vol_convexity_enhancement")]

    ctx = build_context(records, broker="富途", account="sy", rates={"HKDCNY": 0.92})

    row = ctx["open_positions_min"][0]
    assert row["strategy"] == "yield_enhancement"
    assert row["leg_role"] == "sell_put"
    assert row["yield_enhancement_mode"] == "vol_convexity_enhancement"
    assert row["strategy_group_id"] is None
    from src.application.strategy_policy import resolve_position_strategy

    assert resolve_position_strategy(
        position=row,
        config={"symbols": [{"symbol": "9992.HK", "sell_put": {"strategy": "return_first"}}]},
    ).strategy_profile == "short_vol"


@pytest.mark.parametrize(
    ("relationship_fields", "expected"),
    [
        (
            {
                "option_type": "put",
                "strategy": "combo_yield",
                "strategy_group_id": "combo-group-1",
                "leg_role": "funding_put",
            },
            ("combo-group-1", "funding_put", None),
        ),
        (
            {
                "option_type": "call",
                "strategy": "wheel",
                "leg_role": "wheel_call",
                "source_stock_lot_id": "stock-lot-1",
            },
            (None, "wheel_call", "stock-lot-1"),
        ),
    ],
)
def test_build_context_preserves_canonical_strategy_relationships(
    relationship_fields: dict[str, str],
    expected: tuple[str | None, str, str | None],
) -> None:
    ctx = build_context(
        [
            {
                "record_id": "option-lot-1",
                "fields": {
                    "broker": "富途",
                    "account": "lx",
                    "symbol": "NVDA",
                    "status": "open",
                    "side": "short",
                    "contracts": 1,
                    "contracts_open": 1,
                    "currency": "USD",
                    **relationship_fields,
                },
            }
        ],
        broker="富途",
        account="lx",
    )

    row = ctx["open_positions_min"][0]
    assert (
        row["strategy_group_id"],
        row["leg_role"],
        row["source_stock_lot_id"],
    ) == expected


def test_build_context_reads_premium_from_its_key_and_not_from_the_note() -> None:
    """§2/§7: ``note`` is not a payload key, so it supplies no ``premium``.

    ``premium_per_share=`` in the note used to be the last-resort fallback for a
    lot whose payload had no ``premium``. The write side never publishes ``note``
    (``PositionLot.to_dict()`` has no such key), so the fallback could only serve
    rows the convergence batch retired; the premium is read from its own key.
    """
    fields = {
        "broker": "富途",
        "account": "lx",
        "symbol": "NVDA",
        "status": "open",
        "side": "short",
        "option_type": "put",
        "contracts": 1,
        "contracts_open": 1,
        "cash_secured_amount": 1000,
        "currency": "USD",
        "premium_open": "0.88",
        # Deliberately a different number: reading it would show up as ``1.23``.
        "note": "premium_per_share=1.23",
    }

    ctx = build_context(
        [{"record_id": "rec_1", "fields": fields}],
        broker="富途",
        account="lx",
        rates={"USDCNY": 7.2},
    )

    assert ctx["open_positions_min"][0]["premium"] == "0.88"

    # And with no premium key at all, the note supplies nothing.
    del fields["premium_open"]
    ctx = build_context(
        [{"record_id": "rec_1", "fields": fields}],
        broker="富途",
        account="lx",
        rates={"USDCNY": 7.2},
    )

    assert ctx["open_positions_min"][0]["premium"] is None


def test_build_context_exposes_expiration_ymd_and_days_to_expiration() -> None:
    expiration_ms = int(datetime(2026, 5, 3, tzinfo=timezone.utc).timestamp() * 1000)
    observed_at = datetime(2026, 5, 1, 17, tzinfo=timezone.utc)
    as_of_days = (datetime(2026, 5, 3, tzinfo=timezone.utc).date() - expiration_market_date(observed_at, "US")).days
    records = [_lot(cash_secured_amount=1000, currency="USD", strike=120.0, multiplier=100, expiration=expiration_ms,
                    opened_at=1, premium=1.0)]

    ctx = build_context(records, broker="富途", account="lx", rates={"USDCNY": 7.2}, observed_at=observed_at)

    row = ctx["open_positions_min"][0]
    # §7.2: the ms ``expiration`` is no longer a read-model field; the legacy ms
    # input above is still read through into ``expiration_ymd``.
    assert "expiration" not in row
    assert row["expiration_ymd"] == "2026-05-03"
    assert row["days_to_expiration"] == as_of_days
    assert row["strike"] == 120.0
    assert row["multiplier"] == 100
    assert ctx["ledger"]["status"] == "ok"
    assert ctx["ledger"]["fail_closed"] is False


def test_build_context_fail_closed_on_ledger_identity_conflict() -> None:
    expiration_ms = int(datetime(2026, 5, 3, tzinfo=timezone.utc).timestamp() * 1000)
    records = [
        _lot(record_id="dup_lot", cash_secured_amount=12000, currency="USD", strike=120.0, multiplier=100,
             expiration=expiration_ms),
        _lot(record_id="dup_lot", cash_secured_amount=12000, currency="USD", strike=120.0, multiplier=100,
             expiration=expiration_ms),
    ]

    ctx = build_context(records, broker="富途", account="lx", rates={"USDCNY": 7.2})

    assert ctx["ledger"]["status"] == "blocked"
    assert ctx["ledger"]["fail_closed"] is True
    assert ctx["open_positions_min"] == []
    assert ctx["locked_shares_status"] == "unavailable"
    assert ctx["locked_shares_unavailable_reason"] == "option_position_ledger_unavailable"


def test_build_context_requires_broker_on_persisted_rows() -> None:
    records = [
        {
            "record_id": "rec_1",
            "fields": {
                "market": "富途证券（香港）",
                "account": "lx",
                "symbol": "NVDA",
                "status": "open",
                "side": "short",
                "option_type": "put",
                "contracts": 1,
                "contracts_open": 1,
                "cash_secured_amount": 1000,
                "currency": "USD",
            },
        }
    ]

    ctx = build_context(records, broker="富途", account="lx", rates={"USDCNY": 7.2})

    assert ctx["raw_selected_count"] == 0
    assert ctx["open_positions_min"] == []


def test_build_shared_context_requires_broker_on_persisted_rows() -> None:
    shared = build_shared_context(
        [
            {
                "record_id": "rec_1",
                "fields": {
                    "market": "富途",
                    "account": "lx",
                    "symbol": "NVDA",
                    "status": "open",
                    "side": "short",
                    "option_type": "call",
                    "contracts": 1,
                    "contracts_open": 1,
                    "underlying_share_locked": 100,
                },
            }
        ],
        broker="富途",
    )

    assert shared["all_accounts"]["raw_selected_count"] == 0
    assert shared["by_account"] == {}


def test_build_context_scales_cash_secured_for_partial_close() -> None:
    records = [_lot(contracts=4, contracts_closed=3, cash_secured_amount=4000, currency="USD")]

    ctx = build_context(records, broker="富途", account="lx", rates={"USDCNY": 7.2})

    assert ctx["cash_secured_by_symbol_by_ccy"]["NVDA"]["USD"] == 1000.0
    assert ctx["cash_secured_total_by_ccy"]["USD"] == 1000.0
    assert ctx["cash_secured_total_cny"] == 7200.0
    assert ctx["open_positions_min"][0]["contracts_open"] == 1
    assert ctx["open_positions_min"][0]["contracts_closed"] == 3


def test_build_context_keeps_expired_open_put_collateral_until_evidence() -> None:
    observed_at = datetime(2026, 9, 4, 1, 40, tzinfo=timezone.utc)
    records = []
    for lot_id, expiration, secured in (
        ("expired", "2026-03-30", 10_000),
        ("expired-yesterday", "2026-09-03", 11_000),
        ("expires-today", "2026-09-04", 12_000),
    ):
        records.append(
            {
                "record_id": lot_id,
                "fields": {
                    "broker": "富途",
                    "account": "lx",
                    "symbol": "PDD",
                    "status": "open",
                    "side": "short",
                    "option_type": "put",
                    "contracts": 1,
                    "contracts_open": 1,
                    "cash_secured_amount": secured,
                    "currency": "USD",
                    "expiration": int(
                        datetime.fromisoformat(expiration)
                        .replace(tzinfo=timezone.utc)
                        .timestamp()
                        * 1000
                    ),
                },
            }
        )

    ctx = build_context(
        records,
        broker="富途",
        account="lx",
        rates={"USDCNY": 7.2},
        observed_at=observed_at,
    )

    assert [row["lot_id"] for row in ctx["open_positions_min"]] == [
        "expired",
        "expired-yesterday",
        "expires-today",
    ]
    assert ctx["cash_secured_total_by_ccy"] == {"USD": 33_000.0}
    assert ctx["cash_secured_total_cny"] == 237_600.0


def test_build_context_scales_locked_shares_for_partial_close() -> None:
    records = [_lot(account="sy", symbol="AAPL", option_type="call", contracts=3, contracts_open=2,
                    contracts_closed=1, underlying_share_locked=300)]

    ctx = build_context(records, broker="富途", account="sy")

    assert ctx["locked_shares_by_symbol"]["AAPL"] == 200


def test_build_context_uses_multiplier_when_locked_shares_missing() -> None:
    records = [_lot(account="sy", symbol="700.HK", option_type="call", multiplier=500)]

    ctx = build_context(records, broker="富途", account="sy")

    assert ctx["locked_shares_by_symbol"]["0700.HK"] == 500
    assert ctx["open_positions_min"][0]["symbol"] == "0700.HK"


def test_build_context_marks_short_call_lock_unavailable_without_real_multiplier() -> None:
    records = [_lot(account="sy", symbol="700.HK", option_type="call")]

    ctx = build_context(records, broker="富途", account="sy")

    assert "0700.HK" not in ctx["locked_shares_by_symbol"]
    assert ctx["locked_shares_unavailable_by_symbol"]["0700.HK"] == "short_call_locked_shares_basis_missing"
    assert ctx["locked_shares_status"] == "available"


def test_build_context_derives_missing_cash_secured_from_strike_multiplier() -> None:
    records = [_lot(symbol="700.HK", strike=480, multiplier=500, currency="HKD")]

    ctx = build_context(records, broker="富途", account="lx", rates={"HKDCNY": 0.92})

    assert ctx["cash_secured_by_symbol_by_ccy"]["0700.HK"]["HKD"] == 240000.0
    assert ctx["cash_secured_total_cny"] == 220800.0


def test_build_context_marks_short_put_cash_secured_unavailable_when_basis_missing() -> None:
    records = [_lot(symbol="700.HK", strike=480, currency="HKD")]

    ctx = build_context(records, broker="富途", account="lx", rates={"HKDCNY": 0.92})

    assert ctx["cash_secured_by_symbol_by_ccy"] == {}
    assert ctx["cash_secured_total_cny"] is None
    assert ctx["cash_secured_unavailable_by_symbol"]["0700.HK"] == "short_put_cash_secured_basis_missing"
    assert ctx["cash_secured_unavailable_by_ccy"] == {"HKD": ["0700.HK"]}


def test_build_context_marks_short_put_cash_secured_unavailable_when_currency_missing() -> None:
    records = [_lot(symbol="700.HK", strike=480, multiplier=500)]

    ctx = build_context(records, broker="富途", account="lx", rates={"HKDCNY": 0.92})

    assert ctx["cash_secured_by_symbol_by_ccy"] == {}
    assert ctx["cash_secured_total_cny"] is None
    assert ctx["cash_secured_unavailable_by_symbol"]["0700.HK"] == "short_put_cash_secured_currency_missing"


def test_build_context_derives_missing_cash_secured_then_scales_partial_close() -> None:
    records = [_lot(symbol="AAPL", contracts=4, contracts_closed=3, strike=100, multiplier=100, currency="USD")]

    ctx = build_context(records, broker="富途", account="lx", rates={"USDCNY": 7.2})

    assert ctx["cash_secured_by_symbol_by_ccy"]["AAPL"]["USD"] == 10000.0
    assert ctx["cash_secured_total_cny"] == 72000.0


def test_closed_option_leg_keeps_settlement_constraints_while_reason_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.application.ledger.position_context.build_lifecycle_read_models_from_decision_snapshot",
        lambda *_args, **_kwargs: {
            "closed": {
                "lifecycle_state": "settlement_pending",
                "reason_state": "cause_pending",
                "closure_fact": "option_leg_closed",
                "reserved_contracts_by_lot": {"closed": 1},
            },
            "partial": {
                "lifecycle_state": "settlement_pending",
                "reason_state": "cause_pending",
                "closure_fact": "partial_close_observed",
                "reserved_contracts_by_lot": {"partial": 2},
            },
            "closed-call": {
                "lifecycle_state": "settlement_pending",
                "reason_state": "cause_pending",
                "closure_fact": "option_leg_closed",
                "reserved_contracts_by_lot": {"closed-call": 1},
            },
            "partial-call": {
                "lifecycle_state": "settlement_pending",
                "reason_state": "cause_pending",
                "closure_fact": "partial_close_observed",
                "reserved_contracts_by_lot": {"partial-call": 1},
            },
        },
    )
    records = [
        _lot(record_id="closed", symbol="3690.HK", strike=80, multiplier=500, currency="HKD"),
        _lot(record_id="partial", symbol="9992.HK", contracts=3, contracts_open=3,
             strike=140, multiplier=200, currency="HKD"),
        _lot(record_id="closed-call", symbol="0700.HK", option_type="call", multiplier=100),
        _lot(record_id="partial-call", symbol="AAPL", option_type="call",
             contracts=3, contracts_open=3, multiplier=100),
    ]
    snapshot_rows = deepcopy(records)
    for record in records:
        is_call = record["fields"]["option_type"] == "call"
        record["fields"]["strategy"] = "covered_call" if is_call else "sell_put"
        record["fields"]["leg_role"] = "short_call" if is_call else "short_put"

    ctx = build_context(
        records,
        broker="富途",
        account="lx",
        rates={"HKDCNY": 0.8547},
        decision_snapshot={"snapshot_status": "trusted", "normalized_account": "lx", "account_position_lots": snapshot_rows},
    )

    assert ctx["cash_secured_total_by_ccy"] == {"HKD": 124_000.0}
    assert ctx["cash_secured_total_cny"] == 124_000.0 * 0.8547
    assert ctx["locked_shares_by_symbol"] == {"AAPL": 200}
    assert ctx["cash_secured_unavailable_by_symbol"] == {}
    assert ctx["cash_secured_pending_by_symbol_by_ccy"] == {
        "3690.HK": {"HKD": 40_000.0}, "9992.HK": {"HKD": 56_000.0},
    }
    assert ctx["locked_shares_unavailable_by_symbol"] == {
        "0700.HK": "option_close_settlement_pending",
        "AAPL": "option_close_settlement_pending",
    }
    assert ctx["open_positions_min"][0]["contracts_open"] == 1
    from src.application.wheel.capacity import build_shared_coverage_facts
    coverage = build_shared_coverage_facts(
        account="lx",
        portfolio_context=cash_portfolio({"stocks_by_symbol": {
            "0700.HK": {"shares": 500, "can_sell_qty": 500},
            "AAPL": {"shares": 500, "can_sell_qty": 500},
        }}),
        option_context=ctx,
        wheel_read_model={"batches": []},
    )
    assert {item["symbol"]: item["reason"] for item in coverage} == {
        "0700.HK": "option_close_settlement_pending",
        "AAPL": "option_close_settlement_pending",
    }


@pytest.mark.parametrize(("lifecycle_state", "reason_state"), [
    ("settlement_pending", "cause_pending"),
    ("needs_review", "cause_pending"),
    ("needs_review", "needs_review"),
    ("conflict", "cause_pending"),
    ("settlement_pending", "conflict"),
    ("conflict", "conflict"),
])
@pytest.mark.parametrize(("cash_hint", "expected_secured"), [
    (None, 172_000.0), (0, 172_000.0), (40_000.0, 172_000.0), (200_000.0, 200_000.0),
])
def test_fully_closed_pending_put_still_blocks_cash_capacity(
    monkeypatch: pytest.MonkeyPatch, lifecycle_state: str, reason_state: str,
    cash_hint: float | None, expected_secured: float,
) -> None:
    monkeypatch.setattr(
        "src.application.ledger.position_context.build_lifecycle_read_models_from_decision_snapshot",
        lambda *_args, **_kwargs: {
            "closed": {
                "lifecycle_state": lifecycle_state,
                "reason_state": reason_state,
                "closure_fact": "option_leg_closed",
                "reserved_contracts_by_lot": {},
                "pending_close_contracts_by_lot": {"closed": 4},
            }
        },
    )
    records = [_lot(
        record_id="closed", symbol="0700.HK", status="closed",
        contracts=4, contracts_open=0, strike=430, multiplier=100,
        currency="HKD", cash_secured_amount=cash_hint,
    )]
    context = build_context(
        records, broker="富途", account="lx", rates={"HKDCNY": 0.85},
        decision_snapshot={
            "snapshot_status": "trusted", "normalized_account": "lx",
            "account_position_lots": deepcopy(records),
        },
    )
    assert context["cash_secured_total_by_ccy"] == {"HKD": expected_secured}
    assert context["cash_secured_unavailable_by_symbol"] == {}
    assert context["cash_secured_pending_by_symbol_by_ccy"] == {"0700.HK": {"HKD": expected_secured}}


@pytest.mark.parametrize("closed_contracts", [1, 2], ids=["partial_close", "full_close"])
@pytest.mark.parametrize("with_policy", [True, False], ids=["policy", "fallback"])
def test_pending_close_deadline_preserves_funds_constraint_and_brief(
    tmp_path, closed_contracts: int, with_policy: bool,
) -> None:
    from domain.domain.ledger import ContractKey, TradeEvent
    from domain.domain.option_lifecycle import expiration_observation_start_ms
    from src.application.daily_decision_brief_renderer import render_full_brief
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.ledger.decision_snapshot import decision_state_snapshot
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.ledger.writer import (
        persist_trade_event_object, record_zero_price_option_close_atomically,
    )
    from src.application.trades.lifecycle_timing import bind_lifecycle_timing_policy

    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    contract = ContractKey.from_values(
        broker="futu", account="lx", underlying_symbol="PDD", option_type="put",
        strike=100, expiration_ymd="2026-08-21",
    )
    start = expiration_observation_start_ms("2026-08-21", "US")
    assert start is not None
    event_fields = {"contract_key": contract, "currency": "USD", "source": "futu", "multiplier": 100}
    persist_trade_event_object(repo, event=TradeEvent(
        event_id="open-1", event_type="open", event_time_ms=start - 3 * 86400000,
        contracts=2, price=2, lot_id="lot-1", raw_payload={"side": "sell"}, **event_fields,
    ))
    accepted = record_zero_price_option_close_atomically(
        repo,
        contract_identity={
            "account": "lx", "broker": "futu", "futu_account_id": "REAL_1", "symbol": "PDD",
            "option_type": "put", "position_side": "short", "strike": 100, "expiration_ymd": "2026-08-21",
            "currency": "USD", "multiplier": 100, "market": "US",
        },
        evidence={
            "evidence_id": "zero-evidence-1", "evidence_type": "option_zero_price_close",
            "source_type": "broker_deal", "source_event_id": "futu:lx:REAL_1:zero-close-1",
            "contracts": closed_contracts, "price": 0, "event_time_ms": start - 8 * 3600000,
            "received_at_ms": start + 10, "side": "buy", "futu_account_id": "REAL_1",
        },
        base_event=TradeEvent(
            event_id="base-close", event_type="close", event_time_ms=start - 8 * 3600000,
            contracts=closed_contracts, price=0, target_lot_id="lot-1", raw_payload={"side": "buy"}, **event_fields,
        ),
    )
    assert accepted["status"] == "accepted"
    lifecycle_case = repo.list_trade_lifecycle_cases(account="lx")[0]
    deadline = start + 72 * 3600000
    if with_policy:
        bound = bind_lifecycle_timing_policy(
            repo, lifecycle_case=lifecycle_case,
            contract_metadata={
                "settlement_style": "physical", "underlying_security_type": "equity",
                "contract_class": "standard_equity_option",
            },
            trading_days=[
                {"date": "2026-08-21", "type": "TRADING"},
                {"date": "2026-08-24", "type": "TRADING"},
            ],
            calendar_source="test_calendar", calendar_observed_at_ms=start - 86400000,
            apply_changes=True,
        )
        deadline = int(bound["policy"]["settlement_deadline_ms"])
    before_deadline = datetime.fromtimestamp((deadline - 1) / 1000, tz=timezone.utc)
    snapshot = decision_state_snapshot(
        repo, portfolio_scope_id="deadline-review", account="lx",
        source_observed_at=before_deadline.isoformat(), current_decision_now_ms=deadline - 1,
    )
    assert snapshot["snapshot_status"] == "trusted"
    assert snapshot["reason_codes"] == []
    events_before = repo.list_trade_events()
    lots_before = repo.list_position_lots()
    remaining = 2 - closed_contracts

    for offset_ms in (-1, 0, 1):
        now = datetime.fromtimestamp((deadline + offset_ms) / 1000, tz=timezone.utc)
        context = build_context(
            [], broker="futu", account="lx", rates={"USDCNY": 7.0},
            decision_snapshot=snapshot, lifecycle_now_ms=deadline + offset_ms,
        )
        lifecycle = context["position_lifecycle_by_lot"]["lot-1"]
        assert lifecycle["lifecycle_state"] == (
            ("partially_resolved" if remaining else "settlement_pending")
            if offset_ms < 0 else "needs_review"
        )
        if offset_ms >= 0:
            assert lifecycle["lifecycle_reason_codes"] == [
                "settlement_evidence_deadline_elapsed"
                if with_policy else "lifecycle_timing_policy_unavailable",
            ]
        assert bool(lifecycle["timing_policy_hash"]) is with_policy
        assert lifecycle["pending_until_ms"] == deadline
        assert lifecycle["target_contracts_by_lot"] == {"lot-1": 2}
        assert lifecycle["pending_close_contracts_by_lot"] == {"lot-1": closed_contracts}
        assert lifecycle["remaining_contracts_by_lot"] == {"lot-1": remaining}
        assert lifecycle["resolved_contracts_by_lot"] == {"lot-1": closed_contracts}
        assert lifecycle["reason_state"] == "cause_pending"
        assert lifecycle["close_reason"] is None
        assert lifecycle["actionable"] is False
        assert context["cash_secured_total_by_ccy"] == {"USD": 20_000.0}
        assert context["cash_secured_unavailable_by_symbol"] == {}
        assert context["cash_secured_pending_by_symbol_by_ccy"] == {
            "PDD": {"USD": closed_contracts * 10_000.0},
        }
        assert sum(item["contracts_open"] for item in context["open_positions_min"]) == remaining
        portfolio = cash_portfolio({"as_of_utc": now.isoformat(), "cash_by_currency": {"USD": 50000}})
        gaps = []
        funds, _ = _build_funds(portfolio_context=portfolio, option_positions_context=context, data_gaps=gaps)
        assert funds["cash_total_by_currency"] == {"USD": 50000.0}
        assert funds.get("cash_secured_unavailable_by_symbol", {}) == {}
        assert funds["option_opening_available_by_currency"] == {"USD": 30_000.0}
        assert funds["option_opening_available_cny"] is None
        assert funds["option_opening_reliable"] is True
        assert funds["available"] is True
        assert funds["reason"] == "ok"
        rendered = render_full_brief({"account": "lx", "market": "us", "funds": funds})
        pending_amount = f"${closed_contracts * 10_000:,.2f}"
        assert f"PDD 归属未定，已保守扣留担保｜{pending_amount}（未计入可用资金）" in rendered
        assert "可用于期权开仓｜$30,000.00" in rendered
        assert "可用于期权开仓（折CNY）｜—" in rendered
        assert "option_close_settlement_pending" not in rendered

    assert repo.list_trade_events() == events_before
    assert repo.list_position_lots() == lots_before


def test_late_paid_close_preserves_pending_settlement_cash_constraint(tmp_path) -> None:
    from domain.domain.ledger import ContractKey, TradeEvent
    from domain.domain.option_lifecycle import expiration_observation_start_ms
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.ledger.decision_snapshot import decision_state_snapshot
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.ledger.writer import (
        persist_trade_event_object, record_zero_price_option_close_atomically,
    )

    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    contract = ContractKey.from_values(
        broker="futu", account="lx", underlying_symbol="NVDA", option_type="put",
        strike=100, expiration_ymd="2026-08-21",
    )
    start = expiration_observation_start_ms("2026-08-21", "US")
    now = datetime.fromtimestamp((start + 100) / 1000, tz=timezone.utc)
    event_fields = {"contract_key": contract, "currency": "USD", "source": "futu", "multiplier": 100}
    persist_trade_event_object(repo, event=TradeEvent(
        event_id="open-1", event_type="open", event_time_ms=start - 3 * 86400000,
        contracts=2, price=2, lot_id="lot-1", raw_payload={"side": "sell"}, **event_fields,
    ))
    accepted = record_zero_price_option_close_atomically(
        repo,
        contract_identity={
            "account": "lx", "broker": "futu", "futu_account_id": "REAL_1", "symbol": "NVDA",
            "option_type": "put", "position_side": "short", "strike": 100, "expiration_ymd": "2026-08-21",
            "currency": "USD", "multiplier": 100, "market": "US",
        },
        evidence={
            "evidence_id": "zero-evidence-1", "evidence_type": "option_zero_price_close",
            "source_type": "broker_deal", "source_event_id": "futu:lx:REAL_1:zero-close-1",
            "contracts": 1, "price": 0, "event_time_ms": start - 8 * 3600000,
            "received_at_ms": start + 10, "side": "buy", "futu_account_id": "REAL_1",
        },
        base_event=TradeEvent(
            event_id="base-close", event_type="close", event_time_ms=start - 8 * 3600000,
            contracts=1, price=0, target_lot_id="lot-1", raw_payload={"side": "buy"}, **event_fields,
        ),
    )
    assert accepted["status"] == "accepted"
    portfolio = cash_portfolio({"as_of_utc": now.isoformat(), "cash_by_currency": {"USD": 50000}})

    for late_close_received in (False, True):
        if late_close_received:
            persist_trade_event_object(repo, event=TradeEvent(
                event_id="late-paid-close", event_type="close", event_time_ms=start - 10 * 3600000,
                contracts=1, price=0.01, target_lot_id="lot-1", raw_payload={"side": "buy"}, **event_fields,
            ))
        snapshot = decision_state_snapshot(
            repo, portfolio_scope_id="review", account="lx",
            source_observed_at=now.isoformat(), current_decision_now_ms=start + 100,
        )
        assert snapshot["snapshot_status"] == "trusted"
        assert snapshot["reason_codes"] == []
        assert snapshot["projection_diagnostics"] == []
        context = build_context(
            [], broker="futu", account="lx", decision_snapshot=snapshot,
            lifecycle_now_ms=start + 100, observed_at=now,
        )
        model = context["position_lifecycle_by_lot"]["lot-1"]
        assert model["pending_close_contracts_by_lot"] == {"lot-1": 1}
        assert snapshot["account_position_lots"][0]["fields"]["contracts_open"] == int(not late_close_received)
        assert model["lifecycle_state"] == ("conflict" if late_close_received else "partially_resolved")
        assert model["lifecycle_reason_codes"] == (
            ["target_lot_quantity_drift"] if late_close_received else ["close_reason_pending"]
        )
        secured = 10_000.0 if late_close_received else 20_000.0
        assert context["cash_secured_total_by_ccy"] == {"USD": secured}
        assert context["cash_secured_unavailable_by_symbol"] == {}
        assert context["cash_secured_pending_by_symbol_by_ccy"] == {"NVDA": {"USD": 10_000.0}}
        gaps = []
        funds, _ = _build_funds(portfolio_context=portfolio, option_positions_context=context, data_gaps=gaps)
        assert funds["cash_total_reliable"] is True
        assert funds["option_opening_reliable"] is True
        assert funds["available"] is True
        assert funds["option_opening_available_by_currency"] == {"USD": 50_000.0 - secured}
        assert not any(gap.get("kind") == "option_opening_available" for gap in gaps)


@pytest.mark.parametrize("mismatch", [False, True])
def test_closed_option_leg_uses_bound_snapshot_and_preserves_conflict(
    monkeypatch: pytest.MonkeyPatch, mismatch: bool,
) -> None:
    monkeypatch.setattr(
        "src.application.ledger.position_context.build_lifecycle_read_models_from_decision_snapshot",
        lambda *_args, **_kwargs: {
            "lot": {
                "lifecycle_state": "settlement_pending" if mismatch else "conflict",
                "reason_state": "cause_pending" if mismatch else "conflict",
                "closure_fact": "option_leg_closed",
                "reserved_contracts_by_lot": {"lot": 1},
            },
        },
    )
    records = [_lot(record_id="lot", symbol="3690.HK", strike=80, multiplier=500, currency="HKD")]
    snapshot_lot = _lot(record_id="lot", symbol="3690.HK", strike=80, multiplier=500, currency="HKD")
    if mismatch:
        snapshot_lot["fields"]["contracts"] = 2
        snapshot_lot["fields"]["contracts_open"] = 2

    ctx = build_context(
        records,
        broker="富途",
        account="lx",
        rates={"HKDCNY": 0.8547},
        decision_snapshot={"snapshot_status": "trusted", "normalized_account": "lx", "account_position_lots": [snapshot_lot]},
    )

    assert ctx["cash_secured_total_by_ccy"] == {"HKD": 80_000.0 if mismatch else 40_000.0}
    assert ctx["cash_secured_unavailable_by_symbol"] == {}
    assert ctx["cash_secured_pending_by_symbol_by_ccy"] == {"3690.HK": {"HKD": 40_000.0}}


def test_build_context_excludes_closed_or_zero_open_records() -> None:
    records = [
        {
            "record_id": "closed",
            "fields": {
                "broker": "富途",
                "account": "lx",
                "symbol": "NVDA",
                "status": "close",
                "side": "short",
                "option_type": "put",
                "contracts": 1,
                "cash_secured_amount": 1000,
                "currency": "USD",
            },
        },
        {
            "record_id": "zero",
            "fields": {
                "broker": "富途",
                "account": "lx",
                "symbol": "AAPL",
                "status": "open",
                "side": "short",
                "option_type": "call",
                "contracts": 1,
                "contracts_open": 0,
                "contracts_closed": 1,
                "underlying_share_locked": 100,
            },
        },
    ]

    ctx = build_context(records, broker="富途", account="lx", rates={"USDCNY": 7.2})

    assert ctx["open_positions_min"] == []
    assert ctx["cash_secured_by_symbol_by_ccy"] == {}
    assert ctx["locked_shares_by_symbol"] == {}


def test_load_position_lot_records_prefers_position_lots_when_available() -> None:
    class _PrimaryRepo:
        def list_position_lots(self) -> list[dict[str, Any]]:
            return [{"record_id": "lot_1", "fields": {"symbol": "NVDA"}}]

    class _Repo:
        primary_repo = _PrimaryRepo()

        def list_records(self, *, page_size: int = 500) -> list[dict[str, Any]]:
            return [{"record_id": "legacy_1", "fields": {"symbol": "AAPL"}}]

    rows = load_position_lot_records(_Repo())

    assert rows == [{"record_id": "lot_1", "fields": {"symbol": "NVDA"}}]


def test_load_position_lot_records_returns_empty_when_projection_empty() -> None:
    class _PrimaryRepo:
        def list_position_lots(self) -> list[dict[str, Any]]:
            return []

    class _Repo:
        primary_repo = _PrimaryRepo()

        def list_records(self, *, page_size: int = 500) -> list[dict[str, Any]]:
            return [{"record_id": "legacy_1", "fields": {"symbol": "AAPL"}}]

    rows = load_position_lot_records(_Repo())

    assert rows == []


def test_load_position_lot_records_propagates_repository_failure() -> None:
    class _PrimaryRepo:
        def list_position_lots(self) -> list[dict[str, Any]]:
            raise RuntimeError("ledger unavailable")

    class _Repo:
        primary_repo = _PrimaryRepo()

    import pytest  # pyright: ignore[reportMissingImports]

    with pytest.raises(RuntimeError, match="ledger unavailable"):
        load_position_lot_records(_Repo())


def test_list_position_rows_requires_broker_on_persisted_rows() -> None:
    class _Repo:
        def list_position_lots(self) -> list[dict[str, Any]]:
            return [
                {"record_id": "legacy_1", "fields": {"market": "富途", "account": "lx", "symbol": "AAPL", "status": "open"}},
                {"record_id": "lot_1", "fields": {"broker": "富途", "account": "lx", "symbol": "NVDA", "status": "open"}},
            ]

    rows = list_position_rows(_Repo(), broker="富途", account="lx", status="open", limit=10)

    assert [row["lot_id"] for row in rows] == ["lot_1"]
    assert rows[0]["broker"] == "富途"


def test_list_open_short_assignment_rows_is_strict_and_excludes_long_options() -> None:
    class _Repo:
        def list_position_lots(self) -> list[dict[str, Any]]:
            common = {
                "broker": "富途证券(香港)",
                "account": "LX",
                "symbol": "0700.HK",
                "contracts_open": 1,
                "multiplier": 100,
                "strike": 350,
                "currency": "HKD",
                "expiration_ymd": "2026-08-28",
            }
            return [
                {
                    "record_id": "short-put",
                    "fields": {**common, "status": "open", "side": "short", "option_type": "put"},
                },
                {
                    "record_id": "long-call",
                    "fields": {**common, "status": "open", "side": "long", "option_type": "call"},
                },
                {
                    "record_id": "closed-call",
                    "fields": {**common, "status": "closed", "side": "short", "option_type": "call"},
                },
                {
                    "record_id": "other-account",
                    "fields": {
                        **common,
                        "account": "sy",
                        "status": "open",
                        "side": "short",
                        "option_type": "call",
                    },
                },
            ]

    rows = list_open_short_assignment_rows(_Repo(), accounts=["lx"])

    assert [row["lot_id"] for row in rows] == ["short-put"]
    assert rows[0]["account"] == "lx"
    assert rows[0]["option_type"] == "put"
    assert rows[0]["side"] == "short"


def test_list_open_short_assignment_rows_propagates_repository_failure() -> None:
    class _Repo:
        def list_position_lots(self) -> list[dict[str, Any]]:
            raise RuntimeError("ledger unavailable")

    with pytest.raises(RuntimeError) as _caught:
        list_open_short_assignment_rows(_Repo(), accounts=["lx"])
    exc = _caught.value
    assert str(exc) == "ledger unavailable"


def test_build_context_exposes_quantity_aware_combo_yield_groups() -> None:
    group_id = "combo_yield:lx:combo_yield|PDD|PDD_P80_AUG|PDD_C100_SEP"
    records = []
    for lot_id, option_type, side, contracts, expiration, leg_role in (
        ("put-1", "put", "short", 2, "2026-09-18", "sell_put"),
        ("call-1", "call", "long", 1, "2026-09-18", "enhancement_call"),
        ("call-2", "call", "long", 1, "2026-09-18", "enhancement_call"),
    ):
        expiration_ms = int(datetime.fromisoformat(expiration).replace(tzinfo=timezone.utc).timestamp() * 1000)
        records.append(
            {
                "record_id": lot_id,
                "fields": {
                    "broker": "富途",
                    "account": "lx",
                    "symbol": "PDD",
                    "status": "open",
                    "side": side,
                    "option_type": option_type,
                    "contracts": contracts,
                    "contracts_open": contracts,
                    "contracts_closed": 0,
                    "currency": "USD",
                    "strike": 80.0 if option_type == "put" else 100.0,
                    "multiplier": 100,
                    "expiration": expiration_ms,
                        "expiration_ymd": expiration,
                        "opened_at": 1,
                        "premium": 1.0,
                        "strategy": "combo_yield",
                    "leg_role": leg_role,
                    "strategy_group_id": group_id,
                    "strategy_snapshot": {"expiry_structure": "same_expiry", "strategy_group_id": group_id},
                },
            }
        )

    ctx = build_context(records, broker="富途", account="lx", rates={"USDCNY": 7.2})

    assert len(ctx["combo_yield_groups"]) == 1
    group = ctx["combo_yield_groups"][0]
    assert group["strategy_group_id"] == group_id
    assert group["put_contracts_open"] == 2
    assert group["call_contracts_open"] == 2
    assert group["summary_classification"] == "active_combo"
    assert group["evidence_scope"] == "option_lots"


def test_assignment_context_uses_all_brokers_but_capacity_stays_futu():
    records = [_lot(record_id="futu"), _lot(record_id="bank", broker="银行", option_type="call"), _lot(record_id="other", account="sy")]
    ctx = build_context(records, broker="富途", account="lx", decision_snapshot={
        "snapshot_status":"trusted", "normalized_account":"lx", "account_position_lots":records,
    })
    assert {row["broker"] for row in ctx["assignment_positions"]} == {"富途", "银行"}
    assert {row["account"] for row in ctx["assignment_positions"]} == {"lx"}
    assert {row["broker"] for row in ctx["open_positions_min"]} == {"富途"}


def test_assignment_positions_includes_cause_pending_short_put(monkeypatch: pytest.MonkeyPatch):
    lot = _lot(record_id="put-pending-close", status="closed", contracts=2, contracts_open=0, contracts_closed=2)
    monkeypatch.setattr(
        "src.application.ledger.position_context.build_lifecycle_read_models_from_decision_snapshot",
        lambda *_args, **_kwargs: {
            "put-pending-close": {
                "lifecycle_state": "settlement_pending",
                "reason_state": "cause_pending",
                "closure_fact": "option_leg_closed",
                "reserved_contracts_by_lot": {"put-pending-close": 0},
                "pending_close_contracts_by_lot": {"put-pending-close": 2},
            }
        },
    )
    snapshot = {
        "snapshot_status": "trusted",
        "normalized_account": "lx",
        "account_position_lots": [lot],
    }
    ctx = build_context([lot], broker="富途", account="lx", decision_snapshot=snapshot)
    assert len(ctx["assignment_positions"]) == 1
    row = ctx["assignment_positions"][0]
    assert row["lot_id"] == "put-pending-close"
    assert row["status"] == "open"
    assert row["contracts_open"] == 2
    assert row["reason_state"] == "cause_pending"
