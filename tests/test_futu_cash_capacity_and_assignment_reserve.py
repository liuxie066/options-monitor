"""Isolated offline counterexample suite (CE-01 through CE-11) for Futu cash capacity,
Short Put assignment debit-confirmation reserves, OM Bot independent notifications,
and withdrawal force-refresh verification.

All fixtures are 100% synthetic offline data; zero real broker, PM, Feishu, or production access.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from domain.domain.assignment_cash_notification import (
    desired_card_state_for_events,
    reconcile_patch_receipt,
    reconcile_send_receipt,
)
from domain.domain.assignment_cash_reserve import (
    assignment_reserve_summary,
    compute_expected_settlement_date,
    confirm_records,
    extract_short_put_assignment_facts,
    reconcile_assignment_reserves,
    recover_conflict_records,
    undo_confirmations,
)
from domain.domain.cash_occupancy import project_cash_occupancy
from domain.domain.ledger.events import ContractKey, TradeEvent
from domain.domain.risk_capacity import (
    allocate_wheel_put_cash_capacity,
    compute_sell_put_cash_capacity,
    compute_sell_put_effective_cash,
    exact_put_contract_requirement,
    exact_whole_contracts_affordable,
)
from src.application.account_config import resolve_funds_account_broker
from src.application.assignment_cash_notification import (
    handle_assignment_card_callback,
    run_assignment_cash_notifications,
    sweep_pending_card_patches,
)
from src.application.assignment_cash_reserve import (
    create_action_preview,
    database_path as assignment_db_path,
    execute_action_preview,
    execute_card_action,
    observe_assignment_cash_reserves,
    read_state as read_assignment_state,
    transaction as assignment_tx,
    verify_current_assignment_reserves_local,
)
from src.application.ledger.api import read_coherent_ledger_assignment_snapshot
from src.adapters.futu.portfolio_context import (
    build_futu_portfolio_context,
    fetch_futu_portfolio_context,
)
from src.application.inbound.feishu import handle_feishu_payload
from src.application.portfolio_assignment_scenario import _broker_cash_holdings
from src.application.sell_put_cash import sell_put_opening_capacity
from src.application.withdrawal_correction import correction as withdrawal_correction
from src.application import withdrawal_reserve as withdrawal_service
from src.infrastructure.exchange_rates import CurrencyConverter, ExchangeRates
from src.application.channels import feishu_transport
from src.application.channels.feishu_transport import patch_message
from tests.cash_evidence_helpers import cash_portfolio


FX_RATES = {"USDCNY": 7.0, "HKDCNY": 0.9}


def _converter(rates: dict[str, float] | None = None) -> CurrencyConverter:
    r = FX_RATES if rates is None else rates
    return CurrencyConverter(
        ExchangeRates(
            usd_per_cny=(1.0 / r["USDCNY"] if "USDCNY" in r else None),
            cny_per_hkd=r.get("HKDCNY"),
        )
    )


def _weekday_calendar(*, holidays: set[str] | None = None):
    hols = holidays or set()

    def _status(*, market: str, market_date: date) -> dict[str, Any]:
        iso = market_date.isoformat()
        if market_date.weekday() >= 5 or iso in hols:
            return {"status": "closed", "is_trading_day": False}
        return {"status": "trading_day", "is_trading_day": True}

    return _status


def _assignment_event(
    *,
    event_id: str,
    account: str = "lx",
    symbol: str = "NVDA",
    currency: str = "USD",
    strike: float = 100.0,
    multiplier: int = 100,
    contracts: int = 1,
    event_time_ms: int = 1_795_000_000_000,
    lot_id: str = "lot-1",
    stock_settlement: dict[str, Any] | None = None,
    option_fee: float | None = None,
    option_fee_basis: str | None = None,
    option_fee_sha: str | None = None,
    expiration_ymd: str = "2026-11-20",
    side: str = "short",
    option_type: str = "put",
) -> dict[str, Any]:
    raw_payload: dict[str, Any] = {
        "fields": {"side": side, "multiplier": multiplier, "currency": currency},
        "target_lot_id": lot_id,
    }
    if stock_settlement is not None:
        raw_payload["stock_settlement"] = stock_settlement
    if option_fee_basis is not None:
        prov: dict[str, Any] = {"basis": option_fee_basis, "source": "opend.order_fee_query"}
        if option_fee is not None:
            prov["amount"] = str(option_fee)
        if option_fee_sha:
            prov["fee_details_sha256"] = option_fee_sha
            prov["provider_batch_id"] = "batch-1"
        raw_payload["fee_provenance"] = prov
    return {
        "event_id": event_id,
        "event_type": "assignment",
        "event_time_ms": event_time_ms,
        "account": account,
        "symbol": symbol,
        "option_type": option_type,
        "strike": strike,
        "expiration_ymd": expiration_ymd,
        "contracts": contracts,
        "multiplier": multiplier,
        "currency": currency,
        "fees": option_fee or 0.0,
        "lot_id": lot_id,
        "raw_payload": raw_payload,
    }


# ---------------------------------------------------------------------------
# CE-01: HK/US shared pool on same physical Futu account without double allocation
# ---------------------------------------------------------------------------


def test_ce01_shared_hk_us_pool_no_double_allocation_and_no_cross_account_pooling():
    # Single physical Futu account: USD 10,000 + HKD 70,000 (~USD 9,000 at 0.9/7.0) = USD 19,000 shared pool.
    # Built via the real build_shared_cash_capacity_fact constructor with valid account & fx_snapshot.
    from src.application.ledger.wheel_capacity import build_shared_cash_capacity_fact

    conv = _converter()
    fx_snapshot = {
        "schema_version": "exchange_rates.v1",
        "rates": {"USDCNY": 7.0, "HKDCNY": 0.9},
        "observed_at_utc": "2026-12-28T00:00:00+00:00",
        "source": "synthetic",
    }
    portfolio_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 10_000.0, "HKD": 70_000.0},
            "cash_gross_by_currency": {"USD": 10_000.0, "HKD": 70_000.0},
            "source_observed_at": "2026-12-28T00:00:00+00:00",
        },
        account="lx",
        account_id="1001",
    )
    option_ctx = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": "fp-ce01",
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
    }
    fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=portfolio_ctx,
        option_context=option_ctx,
        wheel_read_model={"wheel_branches": []},
        fx_snapshot=fx_snapshot,
    )
    assert fact["status"] == "available"

    # 1) WITHOUT ordinary claim c1: Wheel claim w1 (USD 12,000) gets 1 contract from USD 19,000 pool!
    res_alone = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=[],
        active_wheel_put_intents=[],
        wheel_put_claims=[
            {
                "claim_id": "w1",
                "account": "lx",
                "symbol": "AAPL",
                "wheel_branch_id": "b1",
                "currency": "USD",
                "strike": 120.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
        ],
        convert_currency=lambda amt, src, dst: conv.convert(amt, from_ccy=src, to_ccy=dst),
    )
    alloc_alone = res_alone["allocations"][0]
    assert alloc_alone["allocation_status"] == "allocated"
    assert alloc_alone["granted_contracts"] == 1
    assert abs(float(alloc_alone["capacity_before"]) - 19_000.0) < 1e-4

    # 2) WITH ordinary claim c1 (USD 12,000): only USD 7,000 remains -> w1 gets 0 due to cash exhaustion!
    res_shared = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=[
            {
                "claim_id": "c1",
                "account": "lx",
                "symbol": "NVDA",
                "currency": "USD",
                "strike": 120.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
        ],
        active_wheel_put_intents=[],
        wheel_put_claims=[
            {
                "claim_id": "w1",
                "account": "lx",
                "symbol": "AAPL",
                "wheel_branch_id": "b1",
                "currency": "USD",
                "strike": 120.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
        ],
        convert_currency=lambda amt, src, dst: conv.convert(amt, from_ccy=src, to_ccy=dst),
    )
    alloc_shared = res_shared["allocations"][0]
    assert alloc_shared["granted_contracts"] == 0
    assert alloc_shared["allocation_status"] != "allocated"
    assert abs(float(alloc_shared["capacity_before"]) - 7_000.0) < 1e-4
    assert alloc_shared["allocation_reason"] != "cash_capacity_claim_account_mismatch"

    # 3) Cross-account claim is explicitly rejected by account mismatch (no cross-account pooling).
    res_cross_acct = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=[],
        active_wheel_put_intents=[],
        wheel_put_claims=[
            {
                "claim_id": "w_other",
                "account": "other_acct",
                "symbol": "AAPL",
                "wheel_branch_id": "b2",
                "currency": "USD",
                "strike": 120.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
        ],
        convert_currency=lambda amt, src, dst: conv.convert(amt, from_ccy=src, to_ccy=dst),
    )
    assert res_cross_acct["allocations"][0]["granted_contracts"] == 0
    assert res_cross_acct["allocations"][0]["allocation_reason"] == "cash_capacity_claim_account_mismatch"

    # Compatibility fields (cash_by_currency vs cash_native_effective_by_currency + cash_aggregate_total)
    # MUST NOT double-count aggregates.
    ctx = build_futu_portfolio_context(
        balance_rows=[{
            "currency": "CNH",
            "us_cash": 10_000.0,
            "hk_cash": 0.0,
            "cn_cash": 0.0,
            "fund_assets": 70_000.0,
            "pending_asset": 0.0,
        }],
        position_rows=[],
        account="lx",
        source_observed_at="2026-12-28T00:00:00+00:00",
        cash_source_observed_at="2026-12-28T00:00:00+00:00",
        broker_account_identifiers={"1001"},
        futu_account_id="1001",
        trd_env="REAL",
    )
    withdrawal_service.apply(
        ctx,
        {"status": "available", "reason": "ok", "reserved_by_currency": {}},
        [{"currency": "CNH", "pending_asset": 0.0}],
    )
    assert ctx["cash_native_by_currency"] == {"USD": 10_000.0, "HKD": 0.0, "CNY": 0.0}
    assert ctx["cash_aggregate_total_by_display_currency"] == {"CNY": 70_000.0}
    eff = compute_sell_put_effective_cash(
        native_currency="USD",
        cash_by_currency=ctx["cash_native_effective_by_currency"],
        cash_secured_by_currency={},
        aggregate_cash_by_currency=ctx["cash_aggregate_total_by_display_currency"],
        convert_currency=lambda amt, src, dst: conv.convert(amt, from_ccy=src, to_ccy=dst),
    )
    # Exactly USD 10,000 + CNY 70,000 / 7.0 = USD 20,000 (NOT 30,000!)
    assert eff.available is True
    assert eff.cash_free == pytest.approx(20_000.0)


# ---------------------------------------------------------------------------
# CE-02: Mixed signed pending_asset, aggregate separation, and L003 isolation
# ---------------------------------------------------------------------------


def test_ce02_signed_pending_asset_and_aggregate_isolation():
    conv = _converter()
    # Positive, zero, and negative pending_asset are all valid
    for val in (5000.0, 0.0, -2500.0):
        ccy, parsed = withdrawal_service.pending_cash_component([{"currency": "CNH", "pending_asset": val}])
        assert ccy == "CNY"
        assert parsed == val

    # Invalid / missing pending_asset fails closed
    for bad_row in (
        {"currency": "CNH"},
        {"currency": "CNH", "pending_asset": None},
        {"currency": "CNH", "pending_asset": True},
        {"currency": "CNH", "pending_asset": "-"},
        {"currency": "CNH", "pending_asset": float("nan")},
    ):
        with pytest.raises(ValueError):
            withdrawal_service.pending_cash_component([bad_row])

    # Negative pending_asset reduces net aggregate and cash_by_currency cleanly
    ctx = build_futu_portfolio_context(
        balance_rows=[{
            "currency": "CNH",
            "cn_cash": 10_000.0,
            "us_cash": 1_000.0,
            "hk_cash": 0.0,
            "fund_assets": 20_000.0,
            "pending_asset": -5_000.0,
        }],
        position_rows=[],
        account="lx",
        source_observed_at="2026-12-28T00:00:00+00:00",
        cash_source_observed_at="2026-12-28T00:00:00+00:00",
        broker_account_identifiers={"1001"},
        futu_account_id="1001",
        trd_env="REAL",
    )
    withdrawal_service.apply(
        ctx,
        {"status": "available", "reason": "ok", "reserved_by_currency": {}},
        [{"currency": "CNH", "pending_asset": -5_000.0}],
    )
    assert ctx["cash_native_by_currency"] == {"CNY": 10_000.0, "USD": 1_000.0, "HKD": 0.0}
    assert ctx["cash_aggregate_by_display_currency"] == {"CNY": {"fund_assets": 20_000.0, "pending_asset": -5_000.0}}
    assert ctx["cash_aggregate_total_by_display_currency"] == {"CNY": 15_000.0}

    # Single-currency isolation (even when disp_ccy == native == CNY!):
    # positive aggregate MUST NOT be borrowed as native CNY cash when another currency is blocked.
    isolated_cny = compute_sell_put_effective_cash(
        native_currency="CNY",
        cash_by_currency={"CNY": 10_000.0, "USD": 1_000.0},
        cash_secured_by_currency={},
        aggregate_cash_by_currency={"CNY": 15_000.0},
        blocked_currencies=("HKD",),
        convert_currency=lambda amt, src, dst: conv.convert(amt, from_ccy=src, to_ccy=dst),
    )
    assert isolated_cny.available is True
    assert isolated_cny.cash_free == pytest.approx(10_000.0)

    # Negative aggregate missing FX MUST fail closed (L003: foreign deficit missing FX blocks)
    no_fx = _converter({})
    blocked_neg_agg = compute_sell_put_effective_cash(
        native_currency="USD",
        cash_by_currency={"USD": 20_000.0},
        cash_secured_by_currency={},
        aggregate_cash_by_currency={"CNY": -3_500.0},
        convert_currency=lambda amt, src, dst: no_fx.convert(amt, from_ccy=src, to_ccy=dst),
    )
    assert blocked_neg_agg.available is False
    assert blocked_neg_agg.reason == "cross_currency_secured_cash_fx_unavailable:CNY->USD"

    # Positive aggregate missing FX may be skipped when native pool alone is usable
    skipped_pos_agg = compute_sell_put_effective_cash(
        native_currency="USD",
        cash_by_currency={"USD": 20_000.0},
        cash_secured_by_currency={},
        aggregate_cash_by_currency={"CNY": 15_000.0},
        convert_currency=lambda amt, src, dst: no_fx.convert(amt, from_ccy=src, to_ccy=dst),
    )
    assert skipped_pos_agg.available is True
    assert skipped_pos_agg.cash_free == pytest.approx(20_000.0)


# ---------------------------------------------------------------------------
# CE-03: Snapshot & independent reserve drift across brief, query, candidate, Wheel, stale watermark
# ---------------------------------------------------------------------------


def test_ce03_independent_reserve_drift_and_stale_watermark_rejected(tmp_path: Path):
    from src.application.ledger.assignment_snapshot import read_coherent_ledger_assignment_snapshot

    binding = "futu:REAL:1001"
    db_path, _data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path,
        account="lx",
        event_id="asgn-ce03",
        symbol="NVDA",
        strike=100.0,
        contracts=1,
        currency="USD",
        option_fee=1.0,
        clearing_date="2026-11-23",
    )
    snap = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)
    live_wm = dict(snap["ledger_watermark"])
    live_events = list(snap["trade_events"])
    now_ms = 1_795_100_000_000
    summary1 = observe_assignment_cash_reserves(
        account="lx",
        binding=binding,
        trade_events=live_events,
        ledger_watermark=live_wm,
        runtime_root=tmp_path,
        persist=True,
        now_ms=now_ms,
    )
    assert summary1["reserved_by_currency"] == {"USD": 10_001.0}

    # Stale ledger observation with lower source_generation is rejected!
    with pytest.raises(ValueError, match="stale_ledger_observation"):
        observe_assignment_cash_reserves(
            account="lx",
            binding=binding,
            trade_events=live_events,
            ledger_watermark={
                "source_generation": max(0, int(live_wm["source_generation"]) - 1),
                "decision_input_generation": live_wm["decision_input_generation"],
                "decision_state_fingerprint": "fp-stale",
            },
            runtime_root=tmp_path,
            persist=True,
            now_ms=now_ms + 1000,
        )

    # Confirm the record so frozen capacity sees 0 reserved
    prev = create_action_preview(
        account="lx",
        binding=binding,
        action="confirm",
        event_ids=["asgn-ce03"],
        channel="feishu",
        sender_id="ou_op",
        conversation_id="chat_1",
        runtime_root=tmp_path,
        now_ms=now_ms + 2000,
    )
    confirmed = execute_action_preview(
        preview_id=prev["preview_id"],
        actor="ou_op",
        channel="feishu",
        sender_id="ou_op",
        conversation_id="chat_1",
        operation_id="op-confirm-1",
        runtime_root=tmp_path,
        now_ms=now_ms + 3000,
    )
    frozen_asgn = confirmed["summary"]
    assert frozen_asgn["reserved_by_currency"] == {}

    # Build frozen portfolio_ctx bound to confirmed state & tmp_path
    portfolio_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 20_000.0},
            "cash_gross_by_currency": {"USD": 20_000.0},
            "assignment_cash_reserve": frozen_asgn,
            "reserve_runtime_root": str(tmp_path),
            "option_ctx": {
                "decision_snapshot_status": "trusted",
                "decision_state_fingerprint": live_wm["decision_state_fingerprint"],
                "cash_secured_by_symbol_by_ccy": {},
                "cash_secured_total_by_ccy": {},
                "cash_secured_unavailable_by_symbol": {},
            },
        },
        account="lx",
        account_id="1001",
    )

    # Candidate scan passes while live reserve matches frozen fingerprint & runtime_root
    cap_ok = sell_put_opening_capacity(
        symbol="NVDA",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=portfolio_ctx,
        exchange_rate_converter=_converter(),
        runtime_root=tmp_path,
    )
    assert cap_ok["put_cash_capacity_available"] is True

    # Cross-root mismatch fails closed!
    other_root = tmp_path / "other_root"
    other_root.mkdir()
    cap_wrong_root = sell_put_opening_capacity(
        symbol="NVDA",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=portfolio_ctx,
        exchange_rate_converter=_converter(),
        runtime_root=other_root,
    )
    assert cap_wrong_root["put_cash_capacity_available"] is False
    assert cap_wrong_root["put_cash_capacity_reason"] == "cash_position_snapshot_mismatch"

    # Undo confirmation (ledger untouched!) -> candidate scan, local verifier, and Daily Brief all fail closed!
    undo_prev = create_action_preview(
        account="lx",
        binding=binding,
        action="undo",
        event_ids=["asgn-ce03"],
        channel="feishu",
        sender_id="ou_op",
        conversation_id="chat_1",
        runtime_root=tmp_path,
        now_ms=now_ms + 4000,
    )
    execute_action_preview(
        preview_id=undo_prev["preview_id"],
        actor="ou_op",
        channel="feishu",
        sender_id="ou_op",
        conversation_id="chat_1",
        operation_id="op-undo-1",
        runtime_root=tmp_path,
        now_ms=now_ms + 5000,
    )

    cap_drifted = sell_put_opening_capacity(
        symbol="NVDA",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=portfolio_ctx,
        exchange_rate_converter=_converter(),
        runtime_root=tmp_path,
    )
    assert cap_drifted["put_cash_capacity_available"] is False
    assert cap_drifted["put_cash_capacity_reason"] == "cash_position_snapshot_mismatch"

    # Wheel Phase 2 lock-internal local verifier catches drift immediately
    with pytest.raises(ValueError, match="repreview required"):
        verify_current_assignment_reserves_local(
            account="lx",
            context=portfolio_ctx,
            runtime_root=tmp_path,
            trade_events=live_events,
            decision_state_fingerprint=live_wm["decision_state_fingerprint"],
        )

    # Daily Brief _build_funds catches independent reserve drift too
    from src.application.daily_decision_brief_service import _build_funds

    gaps: list[dict[str, Any]] = []
    funds, _ = _build_funds(
        portfolio_context=portfolio_ctx,
        option_positions_context={
            **portfolio_ctx["option_ctx"],
            "as_of_utc": "2026-12-28T00:00:00+00:00",
        },
        data_gaps=gaps,
        runtime_root=tmp_path,
        account="lx",
    )
    assert funds["option_opening_reliable"] is False
    assert funds["reason"] == "cash_position_snapshot_mismatch"
    assert any(g.get("reason") == "cash_position_snapshot_mismatch" for g in gaps)


# ---------------------------------------------------------------------------
# CE-04: Partial/full assignment, void, fee unknown, real in-place fee backfill conflict
#        recovery, contradiction isolation, unbootstrapped read-only conservative,
#        late backfill non-exemption, stock concentration non-pollution
# ---------------------------------------------------------------------------


def test_ce04_lifecycle_conservation_real_fee_backfill_and_bootstrap_rules(tmp_path: Path):
    from src.application.ledger.order_fee_migration import ActualOrderFee, enrich_order_fees
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    # 1) Unbootstrapped read-only: NEVER writes DB and conservatively counts old & new assignments!
    old_ms = 1_700_000_000_000
    now_ms = 1_795_500_000_000  # > 1000 days later
    old_ev = _assignment_event(
        event_id="asgn-old-complete",
        symbol="AAPL",
        currency="USD",
        strike=150.0,
        contracts=1,
        event_time_ms=old_ms,
        stock_settlement={
            "side": "buy",
            "shares": 100,
            "price": 150.0,
            "currency": "USD",
            "clearing_date": "2023-11-16",
            "fees": 2.0,
            "fee_provenance": {"basis": "actual", "amount": "2.00", "source": "opend.order_fee_query"},
        },
        option_fee=1.0,
        option_fee_basis="actual",
    )
    ro_summary = observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=[old_ev],
        runtime_root=tmp_path,
        persist=False,
        now_ms=now_ms,
    )
    assert not assignment_db_path(tmp_path).exists()
    assert ro_summary["bootstrap_status"] == "uninitialized_conservative"
    assert ro_summary["reserved_by_currency"] == {"USD": 15_003.0}

    # 2) Durable bootstrap exempts old complete item, keeps recent/doubtful pending
    recent_fee_unknown = _assignment_event(
        event_id="asgn-recent-unknown-fee",
        symbol="NVDA",
        currency="USD",
        strike=100.0,
        contracts=2,
        event_time_ms=now_ms - 2 * 86_400_000,
        stock_settlement={"side": "buy", "shares": 200, "price": 100.0, "currency": "USD", "clearing_date": "2026-11-26"},
    )
    boot = observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=[old_ev, recent_fee_unknown],
        runtime_root=tmp_path,
        persist=True,
        now_ms=now_ms,
    )
    assert boot["bootstrap_status"] == "completed"
    assert boot["pending_event_ids"] == ["asgn-recent-unknown-fee"]
    assert boot["fee_unknown_event_ids"] == ["asgn-recent-unknown-fee"]
    assert boot["reserved_by_currency"] == {"USD": 20_000.0}

    # 3) Late backfill of an old-date assignment AFTER bootstrap is NEVER exempted by old date!
    late_old_backfill = _assignment_event(
        event_id="asgn-late-old-backfill",
        symbol="MSFT",
        currency="USD",
        strike=300.0,
        contracts=1,
        event_time_ms=old_ms,
        stock_settlement={
            "side": "buy",
            "shares": 100,
            "price": 300.0,
            "currency": "USD",
            "clearing_date": "2023-11-16",
            "fees": 1.0,
            "fee_provenance": {"basis": "actual", "amount": "1.00", "source": "opend.order_fee_query"},
        },
        option_fee=1.0,
        option_fee_basis="actual",
    )
    after_late = observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=[old_ev, recent_fee_unknown, late_old_backfill],
        runtime_root=tmp_path,
        persist=True,
        now_ms=now_ms + 1000,
    )
    assert "asgn-late-old-backfill" in after_late["pending_event_ids"]
    assert after_late["reserved_by_currency"] == {"USD": 50_002.0}

    # 4) Void event exits reserve automatically; normal buy-to-close / expire_close / call assignment ignored
    void_ev = {"event_id": "void-1", "event_type": "void", "target_event_id": "asgn-late-old-backfill"}
    normal_close = {"event_id": "close-1", "event_type": "close", "account": "lx", "option_type": "put", "contracts": 3, "strike": 100, "multiplier": 100, "currency": "USD"}
    expired = {"event_id": "exp-1", "event_type": "expire_close", "account": "lx", "option_type": "put", "contracts": 2, "strike": 100, "multiplier": 100, "currency": "USD"}
    call_asgn = _assignment_event(event_id="asgn-call", option_type="call", strike=200.0)
    after_void = observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=[old_ev, recent_fee_unknown, late_old_backfill, void_ev, normal_close, expired, call_asgn],
        runtime_root=tmp_path,
        persist=True,
        now_ms=now_ms + 2000,
    )
    assert after_void["pending_event_ids"] == ["asgn-recent-unknown-fee"]
    assert after_void["reserved_by_currency"] == {"USD": 20_000.0}

    # 5) Contradictory HKD stock_settlement isolates ONLY HKD, leaves USD healthy; fixing ledger auto-recovers
    bad_hk = _assignment_event(
        event_id="asgn-hk-bad",
        symbol="0700.HK",
        currency="HKD",
        strike=320.0,
        contracts=1,
        event_time_ms=now_ms,
        stock_settlement={"side": "sell", "shares": 100, "price": 320.0, "currency": "HKD"},
    )
    with_conflict = observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=[recent_fee_unknown, bad_hk],
        runtime_root=tmp_path,
        persist=True,
        now_ms=now_ms + 3000,
    )
    assert with_conflict["blocked_currencies"] == ["HKD"]
    assert with_conflict["reserved_by_currency"] == {"USD": 20_000.0}
    occ = project_cash_occupancy(
        account="lx",
        cash_by_currency={"USD": 50_000.0, "HKD": 100_000.0},
        option_ctx={
            "decision_snapshot_status": "trusted",
            "cash_secured_total_by_ccy": {"USD": 30_000.0},
            "cash_secured_by_symbol_by_ccy": {},
        },
        cash_usable=True,
        withdrawal_usable=True,
        assigned_by_currency=with_conflict["reserved_by_currency"],
        assigned_blocked_currencies=with_conflict["blocked_currencies"],
        assigned_usable=True,
    )
    assert occ.scope_status == "partial"
    assert occ.by_currency["USD"]["status"] == "available"
    assert occ.by_currency["USD"]["confirmed"] == 30_000.0
    assert occ.by_currency["USD"]["assigned_reserved"] == 20_000.0
    assert occ.by_currency["USD"]["conservative_available"] == 0.0
    assert occ.by_currency["HKD"]["status"] == "unavailable"

    fixed_hk = _assignment_event(
        event_id="asgn-hk-bad",
        symbol="0700.HK",
        currency="HKD",
        strike=320.0,
        contracts=1,
        event_time_ms=now_ms,
        stock_settlement={"side": "buy", "shares": 100, "price": 320.0, "currency": "HKD"},
    )
    recovered_hk = observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=[recent_fee_unknown, fixed_hk],
        runtime_root=tmp_path,
        persist=True,
        now_ms=now_ms + 4000,
    )
    assert recovered_hk["blocked_currencies"] == []
    assert recovered_hk["reserved_by_currency"] == {"HKD": 32_000.0, "USD": 20_000.0}

    # 6) Stock concentration valuation is NOT polluted by assignment cash reserve!
    p_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 50_000.0},
            "cash_gross_by_currency": {"USD": 50_000.0},
            "assignment_cash_reserve": {"status": "available", "reserved_by_currency": {"USD": 20_000.0}, "blocked_currencies": []},
            "exchange_rates": {"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}},
        },
        account="lx",
        account_id="1001",
    )
    val_rows, _ = _broker_cash_holdings("lx", p_ctx, for_capacity=False)
    cap_rows, _ = _broker_cash_holdings("lx", p_ctx, for_capacity=True)
    assert Decimal(val_rows[0]["quantity"]) == Decimal("50000")
    assert Decimal(cap_rows[0]["quantity"]) == Decimal("30000")

    # 7) Real offline in-place fee backfill via order_fee_migration.enrich_order_fees on real SQLite ledger!
    ledger_dir = tmp_path / "real_ledger"
    ledger_dir.mkdir()
    repo = SQLiteOptionPositionsRepository(ledger_dir / "option_positions.sqlite3")
    ck = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=100.0,
        expiration_ymd="2026-11-20",
    )
    open_ev = TradeEvent(
        event_id="open-nvda-1",
        event_type="open",
        event_time_ms=1_795_000_000_000,
        contract_key=ck,
        contracts=5,
        price=2.0,
        currency="USD",
        source="test",
        multiplier=100,
        lot_id="lot-nvda-1",
        raw_payload={"fields": {"side": "short", "multiplier": 100}},
    )
    asgn_partial = TradeEvent(
        event_id="asgn-nvda-2",
        event_type="assignment",
        event_time_ms=1_795_100_000_000,
        contract_key=ck,
        contracts=2,
        price=0.0,
        currency="USD",
        source="option_lifecycle_decision",
        multiplier=100,
        lot_id="lot-nvda-1",
        target_lot_id="lot-nvda-1",
        raw_payload={
            "fields": {"side": "short", "multiplier": 100},
            "target_lot_id": "lot-nvda-1",
            "fee_provenance": {"basis": "actual", "amount": "0.00", "source": "lifecycle.assignment"},
            "stock_settlement": {
                "side": "buy",
                "shares": 200,
                "price": 100.0,
                "currency": "USD",
                "market": "US",
                "order_id": "ORD-STK-1",
                "futu_account_id": "1001",
                "trd_env": "REAL",
                "clearing_date": "2026-11-23",
                "fees": 0.0,
                "fee_provenance": {"basis": "missing", "reason": "pending_fee_sync"},
            },
        },
    )
    repo.upsert_trade_event(open_ev)
    repo.upsert_trade_event(asgn_partial)

    snap_before = read_coherent_ledger_assignment_snapshot(repo, account="lx", as_of_ms=1_795_200_000_000)
    sg_before = snap_before["ledger_watermark"]["source_generation"]
    res_db = ledger_dir / "reserves.sqlite3"
    s1 = observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=snap_before["trade_events"],
        ledger_watermark=snap_before["ledger_watermark"],
        path=res_db,
        persist=True,
        now_ms=1_795_200_000_000,
    )
    # 5 opened, 2 assigned -> 2 assigned reserved ($20,000), fee unknown
    assert s1["reserved_by_currency"] == {"USD": 20_000.0}
    assert s1["fee_unknown_event_ids"] == ["asgn-nvda-2"]

    # Operator confirms before stock fee backfill arrives
    p_conf = create_action_preview(
        account="lx",
        binding="futu:REAL:1001",
        action="confirm",
        event_ids=["asgn-nvda-2"],
        channel="feishu",
        sender_id="ou_op",
        conversation_id="c1",
        path=res_db,
        now_ms=1_795_200_100_000,
    )
    execute_action_preview(
        preview_id=p_conf["preview_id"],
        actor="ou_op",
        channel="feishu",
        sender_id="ou_op",
        conversation_id="c1",
        operation_id="op-real-confirm",
        path=res_db,
        now_ms=1_795_200_200_000,
    )

    # Real in-place fee backfill via order_fee_migration.enrich_order_fees (UPDATEs event_json in place!)
    fee_obs = ActualOrderFee(
        broker="富途",
        account="lx",
        futu_account_id="1001",
        order_id="ORD-STK-1",
        amount=Decimal("4.75"),
        currency="USD",
        event_kind="stock_settlement",
        dealt_quantity=Decimal("200"),
        observed_at_ms=1_795_200_300_000,
        provider_batch_id="batch-fee-1",
        fee_details_sha256="a" * 64,
    )
    mig = enrich_order_fees(
        repo,
        account="lx",
        start_ms=1_794_000_000_000,
        end_exclusive_ms=1_796_000_000_000,
        actual_fees=[fee_obs],
        apply=True,
        applied_at_ms=1_795_200_300_000,
    )
    assert mig["status_counts_by_event_kind"]["stock_settlement"]["committed"] == 1

    snap_after = read_coherent_ledger_assignment_snapshot(repo, account="lx", as_of_ms=1_795_200_400_000)
    assert snap_after["ledger_watermark"]["source_generation"] > sg_before
    # Sync MUST succeed (not rejected as stale!) and enter post_confirm_fact_change conflict!
    s2 = observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=snap_after["trade_events"],
        ledger_watermark=snap_after["ledger_watermark"],
        path=res_db,
        persist=True,
        now_ms=1_795_200_400_000,
    )
    assert s2["blocked_currencies"] == ["USD"]
    assert s2["conflict_event_ids"] == ["asgn-nvda-2"]

    # Operator previews & executes recover_to_pending -> adopts $20,004.75, then re-confirms cleanly!
    p_rec = create_action_preview(
        account="lx",
        binding="futu:REAL:1001",
        action="recover_to_pending",
        event_ids=["asgn-nvda-2"],
        channel="feishu",
        sender_id="ou_op",
        conversation_id="c1",
        path=res_db,
        now_ms=1_795_200_500_000,
    )
    rec_res = execute_action_preview(
        preview_id=p_rec["preview_id"],
        actor="ou_op",
        channel="feishu",
        sender_id="ou_op",
        conversation_id="c1",
        operation_id="op-real-recover",
        path=res_db,
        now_ms=1_795_200_600_000,
    )
    assert rec_res["summary"]["blocked_currencies"] == []
    assert rec_res["summary"]["reserved_by_currency"] == {"USD": 20_004.75}
    assert rec_res["summary"]["fee_unknown_event_ids"] == []

    # Re-confirm with updated fee
    p_reconf = create_action_preview(
        account="lx",
        binding="futu:REAL:1001",
        action="confirm",
        event_ids=["asgn-nvda-2"],
        channel="feishu",
        sender_id="ou_op",
        conversation_id="c1",
        path=res_db,
        now_ms=1_795_200_700_000,
    )
    reconf_res = execute_action_preview(
        preview_id=p_reconf["preview_id"],
        actor="ou_op",
        channel="feishu",
        sender_id="ou_op",
        conversation_id="c1",
        operation_id="op-real-reconfirm",
        path=res_db,
        now_ms=1_795_200_800_000,
    )
    assert reconf_res["summary"]["reserved_by_currency"] == {}

    # Unrelated account/event advancing global source_generation MUST NOT trigger conflict!
    other_ck = ContractKey.from_values(
        broker="futu",
        account="sy",
        underlying_symbol="AAPL",
        option_type="put",
        strike=200.0,
        expiration_ymd="2026-12-18",
    )
    repo.upsert_trade_event(
        TradeEvent(
            event_id="open-sy-1",
            event_type="open",
            event_time_ms=1_795_200_900_000,
            contract_key=other_ck,
            contracts=1,
            price=1.5,
            currency="USD",
            source="test",
            multiplier=100,
            lot_id="lot-sy-1",
            raw_payload={"fields": {"side": "short", "multiplier": 100}},
        ),
    )
    snap_after_unrelated = read_coherent_ledger_assignment_snapshot(repo, account="lx", as_of_ms=1_795_201_000_000)
    assert snap_after_unrelated["ledger_watermark"]["source_generation"] > snap_after["ledger_watermark"]["source_generation"]
    s3 = observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=snap_after_unrelated["trade_events"],
        ledger_watermark=snap_after_unrelated["ledger_watermark"],
        path=res_db,
        persist=True,
        now_ms=1_795_201_000_000,
    )
    assert s3["blocked_currencies"] == []
    assert s3["conflict_event_ids"] == []
    assert s3["reserved_by_currency"] == {}


# ---------------------------------------------------------------------------
# CE-05: Merged selective confirm, state_version/round anti-replay, idempotency
# ---------------------------------------------------------------------------


def test_ce05_selective_confirm_undo_version_anti_replay_and_idempotency(tmp_path: Path):
    binding = "futu:REAL:1001"
    now_ms = 1_795_100_000_000
    events = [
        _assignment_event(event_id=f"e{i}", symbol=sym, strike=100.0 * i, contracts=1, event_time_ms=now_ms)
        for i, sym in ((1, "NVDA"), (2, "AAPL"), (3, "MSFT"))
    ]
    sent_cards: list[dict[str, Any]] = []
    patched_cards: list[dict[str, Any]] = []

    def send_fn(**kwargs):
        sent_cards.append(kwargs)
        return {"outcome": "sent", "message_id": f"om_msg_{len(sent_cards)}"}

    def patch_fn(**kwargs):
        patched_cards.append(kwargs)
        return {"outcome": "sent"}

    run = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=send_fn,
        patch_fn=patch_fn,
        runtime_root=tmp_path,
        now_ms=now_ms,
    )
    # 3 USD assignments merged into 1 card
    assert len(sent_cards) == 1
    card_id = run["delivery_results"][0]["card_id"]

    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        st = read_assignment_state(conn, "lx")
    v1_e1 = st["records"]["e1"]["state_version"]
    v1_e2 = st["records"]["e2"]["state_version"]
    v1_e3 = st["records"]["e3"]["state_version"]
    fp_e1 = st["records"]["e1"]["evidence_fingerprint"]
    fp_e2 = st["records"]["e2"]["evidence_fingerprint"]
    fp_e3 = st["records"]["e3"]["evidence_fingerprint"]

    # Admin write policy for CE-05 card callbacks (read-only allowlist alone is never sufficient).
    from src.application.bot.control.operation_policy import InboundOperationPolicy

    admin_policy = InboundOperationPolicy(
        operations_enabled=True,
        trade_write_enabled=True,
        symbol_write_enabled=False,
        upgrade_write_enabled=False,
        model_write_enabled=False,
        monitor_run_enabled=False,
        admin_senders=("feishu:ou_operator_a", "feishu:ou_operator_b"),
    )
    import os
    old_hmac = os.environ.get("OM_INBOUND_OPERATION_HMAC_KEY")
    os.environ["OM_INBOUND_OPERATION_HMAC_KEY"] = "test-ce05-hmac-key-0123456789abcdef"
    try:
        # Selectively confirm e1 & e2, leaving e3 pending ($30,000)
        r_sel = handle_assignment_card_callback(
            callback_value={
                "card_id": card_id,
                "card_version": 1,
                "action": "confirm",
                "event_ids": ["e1", "e2"],
                "expected_versions": {"e1": v1_e1, "e2": v1_e2},
                "expected_evidence_fingerprints": {"e1": fp_e1, "e2": fp_e2},
            },
            sender_id="ou_operator_a",
            allowed_senders="ou_operator_a,ou_operator_b",
            operation_id="op-sel-1",
            operation_policy=admin_policy,
            expected_binding=binding,
            ledger_trade_events=events,
            patch_fn=patch_fn,
            runtime_root=tmp_path,
            now_ms=now_ms + 1000,
        )
        assert r_sel["summary"]["reserved_by_currency"] == {"USD": 30_000.0}
        assert r_sel["summary"]["pending_event_ids"] == ["e3"]
        round1 = r_sel["confirmation_round_id"]

        # Same operation_id idempotently replays original receipt
        r_replay = handle_assignment_card_callback(
            callback_value={
                "card_id": card_id,
                "card_version": 1,
                "action": "confirm",
                "event_ids": ["e1", "e2"],
                "expected_versions": {"e1": v1_e1, "e2": v1_e2},
                "expected_evidence_fingerprints": {"e1": fp_e1, "e2": fp_e2},
            },
            sender_id="ou_operator_a",
            allowed_senders="ou_operator_a,ou_operator_b",
            operation_id="op-sel-1",
            operation_policy=admin_policy,
            expected_binding=binding,
            ledger_trade_events=events,
            patch_fn=patch_fn,
            runtime_root=tmp_path,
            now_ms=now_ms + 1500,
        )
        assert r_replay["idempotent_replay"] is True

        # Operator A undoes e1 -> e1 returns to pending with bumped state_version (v3)!
        undo_prev = create_action_preview(
            account="lx",
            binding=binding,
            action="undo",
            event_ids=["e1"],
            channel="feishu",
            sender_id="ou_operator_a",
            conversation_id="chat-1",
            runtime_root=tmp_path,
            now_ms=now_ms + 2000,
        )
        execute_action_preview(
            preview_id=undo_prev["preview_id"],
            actor="ou_operator_a",
            channel="feishu",
            sender_id="ou_operator_a",
            conversation_id="chat-1",
            operation_id="op-undo-e1",
            runtime_root=tmp_path,
            now_ms=now_ms + 2100,
        )

        # Anti-replay: Operator B clicks OLD card button (same financial hash, stale card_version/state_version) -> REJECTED!
        with pytest.raises(ValueError, match="assignment_card_version_stale|assignment_state_version_mismatch"):
            handle_assignment_card_callback(
                callback_value={
                    "card_id": card_id,
                    "card_version": 1,
                    "action": "confirm",
                    "event_ids": ["e1"],
                    "expected_versions": {"e1": v1_e1},
                    "expected_evidence_fingerprints": {"e1": fp_e1},
                },
                sender_id="ou_operator_b",
                allowed_senders="ou_operator_a,ou_operator_b",
                operation_id="op-stale-click",
                operation_policy=admin_policy,
                expected_binding=binding,
                ledger_trade_events=events,
                runtime_root=tmp_path,
                now_ms=now_ms + 2500,
            )
    finally:
        if old_hmac is None:
            os.environ.pop("OM_INBOUND_OPERATION_HMAC_KEY", None)
        else:
            os.environ["OM_INBOUND_OPERATION_HMAC_KEY"] = old_hmac

    # Even with updated card_version, stale state_version is rejected!
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        cur_card_v = conn.execute("SELECT card_version FROM assignment_notification_cards WHERE card_id = ?", (card_id,)).fetchone()[0]
    with pytest.raises(ValueError, match="assignment_state_version_mismatch"):
        execute_card_action(
            card_id=card_id,
            card_version=cur_card_v,
            action="confirm",
            event_ids=["e1"],
            expected_versions={"e1": v1_e1},
            expected_evidence_fingerprints={"e1": fp_e1},
            actor="ou_operator_b",
            operation_id="op-stale-state-v",
            runtime_root=tmp_path,
            now_ms=now_ms + 2600,
        )

    # Re-confirm e1 (new round2), then stale undo targeting old round1 MUST be rejected!
    p_e1 = create_action_preview(
        account="lx",
        binding=binding,
        action="confirm",
        event_ids=["e1"],
        channel="feishu",
        sender_id="ou_operator_a",
        conversation_id="chat-1",
        runtime_root=tmp_path,
        now_ms=now_ms + 3000,
    )
    r_e1_new = execute_action_preview(
        preview_id=p_e1["preview_id"],
        actor="ou_operator_a",
        channel="feishu",
        sender_id="ou_operator_a",
        conversation_id="chat-1",
        operation_id="op-reconf-e1",
        runtime_root=tmp_path,
        now_ms=now_ms + 3100,
    )
    assert r_e1_new["confirmation_round_id"] != round1
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        st_now = read_assignment_state(conn, "lx")
    with pytest.raises(ValueError, match="assignment_confirmation_round_mismatch"):
        undo_confirmations(
            st_now,
            event_ids=["e1"],
            expected_versions={"e1": st_now["records"]["e1"]["state_version"]},
            expected_rounds={"e1": round1},
            actor="ou_operator_a",
            operation_id="op-stale-round-undo",
            now_ms=now_ms + 3200,
        )

    # Expired command preview is rejected
    p_exp = create_action_preview(
        account="lx",
        binding=binding,
        action="confirm",
        event_ids=["e3"],
        channel="feishu",
        sender_id="ou_operator_a",
        conversation_id="chat-1",
        runtime_root=tmp_path,
        now_ms=now_ms + 4000,
        ttl_sec=60,
    )
    with pytest.raises(ValueError, match="assignment_preview_expired"):
        execute_action_preview(
            preview_id=p_exp["preview_id"],
            actor="ou_operator_a",
            channel="feishu",
            sender_id="ou_operator_a",
            conversation_id="chat-1",
            operation_id="op-exp-confirm",
            runtime_root=tmp_path,
            now_ms=now_ms + 4000 + 61_000,
        )

    # Confirm last item e3 -> original card patched to completed & stops reminders
    old_hmac2 = os.environ.get("OM_INBOUND_OPERATION_HMAC_KEY")
    os.environ["OM_INBOUND_OPERATION_HMAC_KEY"] = "test-ce05-hmac-key-0123456789abcdef"
    try:
        with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
            cur_card_v = conn.execute("SELECT card_version FROM assignment_notification_cards WHERE card_id = ?", (card_id,)).fetchone()[0]
        handle_assignment_card_callback(
            callback_value={
                "card_id": card_id,
                "card_version": cur_card_v,
                "action": "confirm",
                "event_ids": ["e3"],
                "expected_versions": {"e3": v1_e3},
                "expected_evidence_fingerprints": {"e3": fp_e3},
            },
            sender_id="ou_operator_a",
            allowed_senders="ou_operator_a,ou_operator_b",
            operation_id="op-confirm-last",
            operation_policy=admin_policy,
            expected_binding=binding,
            ledger_trade_events=events,
            allowed_route_keys=["default"],
            patch_fn=patch_fn,
            runtime_root=tmp_path,
            now_ms=now_ms + 5000,
        )
    finally:
        if old_hmac2 is None:
            os.environ.pop("OM_INBOUND_OPERATION_HMAC_KEY", None)
        else:
            os.environ["OM_INBOUND_OPERATION_HMAC_KEY"] = old_hmac2
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        card_row = conn.execute("SELECT card_state FROM assignment_notification_cards WHERE card_id = ?", (card_id,)).fetchone()
    assert card_row["card_state"] == "completed"


# ---------------------------------------------------------------------------
# CE-06: HK T+2 / US T+1 cadence, failed/unknown delivery, zero-pending PATCH recovery,
#        in-flight send & PATCH interleaving, unauthorized callback rejection
# ---------------------------------------------------------------------------


def test_ce06_settlement_calendar_delivery_recovery_and_inflight_interleaving(tmp_path: Path, monkeypatch):
    # 1) Settlement date priority: clearing_date > US T+1 / HK T+2 (skipping weekend/holiday) > None
    cal = _weekday_calendar(holidays={"2026-11-24"})
    # Explicit clearing_date wins
    d1, src1 = compute_expected_settlement_date(
        event_time_ms=1_795_000_000_000,
        origin_market="HK",
        stock_settlement={"clearing_date": "2026-11-27"},
        market_day_status_fn=cal,
    )
    assert (d1, src1) == ("2026-11-27", "clearing_date")
    # Friday 2026-11-20 trade -> US T+1 = Mon 2026-11-23; HK T+2 (with Tue 11-24 holiday) = Wed 2026-11-25!
    fri_us_ms = int(datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc).timestamp() * 1000)
    d_us, src_us = compute_expected_settlement_date(
        event_time_ms=fri_us_ms, origin_market="US", stock_settlement=None, market_day_status_fn=cal,
    )
    assert (d_us, src_us) == ("2026-11-23", "market_calendar_t1")
    fri_hk_ms = int(datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc).timestamp() * 1000)
    d_hk, src_hk = compute_expected_settlement_date(
        event_time_ms=fri_hk_ms, origin_market="HK", stock_settlement=None, market_day_status_fn=cal,
    )
    assert (d_hk, src_hk) == ("2026-11-25", "market_calendar_t2")
    # Missing calendar -> None (no false overdue)
    d_none, src_none = compute_expected_settlement_date(
        event_time_ms=fri_hk_ms, origin_market="HK", stock_settlement=None, market_day_status_fn=None,
    )
    assert (d_none, src_none) == (None, "unavailable")

    # 2) Delivery cadence + failed retry (no premature overdue marker) + weekly summary + zero-pending PATCH recovery
    ev = _assignment_event(
        event_id="e-hk-1",
        symbol="0700.HK",
        currency="HKD",
        strike=320.0,
        contracts=1,
        event_time_ms=fri_hk_ms,
    )
    send_log: list[dict[str, Any]] = []
    patch_log: list[dict[str, Any]] = []
    send_mode = {"mode": "sent"}
    patch_mode = {"mode": "sent"}

    def send_fn(**kwargs):
        send_log.append(kwargs)
        if send_mode["mode"] == "failed":
            return {"outcome": "failed", "error": "rate_limit"}
        if send_mode["mode"] == "unknown":
            raise TimeoutError("network timeout")
        return {"outcome": "sent", "message_id": f"msg-{len(send_log)}"}

    def patch_fn(**kwargs):
        patch_log.append(kwargs)
        if patch_mode["mode"] == "failed":
            return {"outcome": "failed"}
        return {"outcome": "sent"}

    # Initial reminder on Fri 2026-11-20
    r1 = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev],
        send_fn=send_fn, patch_fn=patch_fn, runtime_root=tmp_path,
        now_ms=fri_hk_ms + 3_600_000, market_day_status_fn=cal,
    )
    assert r1["delivery_results"][0]["trigger_kind"] == "initial"
    assert len(send_log) == 1

    # On Thu 2026-11-26 (past HK T+2 = 2026-11-25): first overdue attempt FAILS -> must NOT mark overdue sent!
    thu_ms = int(datetime(2026, 11, 26, 4, 0, tzinfo=timezone.utc).timestamp() * 1000)
    send_mode["mode"] = "failed"
    r_fail = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev],
        send_fn=send_fn, patch_fn=patch_fn, runtime_root=tmp_path,
        now_ms=thu_ms, market_day_status_fn=cal,
    )
    assert r_fail["delivery_results"][0]["outcome"] == "failed"
    failed_idem = send_log[-1]["idempotency_key"]

    # Retry 10 min later succeeds with SAME idempotency_key and marks overdue_once!
    send_mode["mode"] = "sent"
    r_retry = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev],
        send_fn=send_fn, patch_fn=patch_fn, runtime_root=tmp_path,
        now_ms=thu_ms + 10 * 60_000, market_day_status_fn=cal,
    )
    assert r_retry["delivery_results"][0]["outcome"] == "sent"
    assert send_log[-1]["idempotency_key"] == failed_idem
    assert r_retry["delivery_results"][0]["trigger_kind"] == "overdue_once"

    # Next day: NO duplicate overdue reminder!
    r_noop = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev],
        send_fn=send_fn, patch_fn=patch_fn, runtime_root=tmp_path,
        now_ms=thu_ms + 86_400_000, market_day_status_fn=cal,
    )
    assert r_noop["delivery_results"] == []

    # 8 days later -> weekly_summary #1; 15 days later -> weekly_summary #2 (distinct week_bucket)
    r_w1 = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev],
        send_fn=send_fn, patch_fn=patch_fn, runtime_root=tmp_path,
        now_ms=thu_ms + 8 * 86_400_000, market_day_status_fn=cal,
    )
    assert r_w1["delivery_results"][0]["trigger_kind"] == "weekly_summary"
    r_w2 = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev],
        send_fn=send_fn, patch_fn=patch_fn, runtime_root=tmp_path,
        now_ms=thu_ms + 15 * 86_400_000, market_day_status_fn=cal,
    )
    assert r_w2["delivery_results"][0]["trigger_kind"] == "weekly_summary"
    assert r_w2["delivery_results"][0]["week_bucket"] != r_w1["delivery_results"][0]["week_bucket"]

    # Confirm the ONLY record while PATCH initially fails (leaving 0 pending records!)
    patch_mode["mode"] = "failed"
    p_last = create_action_preview(
        account="lx", binding="futu:REAL:1001", action="confirm", event_ids=["e-hk-1"],
        channel="feishu", sender_id="ou_op", conversation_id="chat-1",
        runtime_root=tmp_path, now_ms=thu_ms + 16 * 86_400_000,
    )
    execute_action_preview(
        preview_id=p_last["preview_id"], actor="ou_op", channel="feishu",
        sender_id="ou_op", conversation_id="chat-1", operation_id="op-confirm-hk-last",
        runtime_root=tmp_path, now_ms=thu_ms + 16 * 86_400_000 + 1000,
    )
    # Periodic cycle with 0 pending records: first sweep PATCH fails -> stays patch_pending
    r_p_fail = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev],
        send_fn=send_fn, patch_fn=patch_fn, runtime_root=tmp_path,
        now_ms=thu_ms + 16 * 86_400_000 + 2000, market_day_status_fn=cal,
    )
    assert r_p_fail["patch_results"]
    assert all(p["card_state"] == "patch_pending" for p in r_p_fail["patch_results"])

    # Next cycle (still 0 pending records!) PATCH succeeds -> cards advance to completed!
    patch_mode["mode"] = "sent"
    r_p_ok = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev],
        send_fn=send_fn, patch_fn=patch_fn, runtime_root=tmp_path,
        now_ms=thu_ms + 16 * 86_400_000 + 10 * 60_000, market_day_status_fn=cal,
    )
    assert r_p_ok["patch_results"]
    assert all(p["card_state"] == "completed" for p in r_p_ok["patch_results"])

    # 3) Unknown send outcome freezes delivery (no duplicate card sent on next cycle)
    unk_root = tmp_path / "unk_root"
    unk_root.mkdir()
    ev_u = _assignment_event(event_id="e-unk", symbol="NVDA", currency="USD", event_time_ms=fri_us_ms)
    unk_sends: list[Any] = []

    def send_unk(**kwargs):
        unk_sends.append(kwargs)
        raise TimeoutError("socket read timeout")

    r_u1 = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev_u],
        send_fn=send_unk, patch_fn=patch_fn, runtime_root=unk_root, now_ms=fri_us_ms + 1000,
    )
    assert r_u1["delivery_results"][0]["outcome"] == "unknown"
    r_u2 = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev_u],
        send_fn=send_unk, patch_fn=patch_fn, runtime_root=unk_root, now_ms=fri_us_ms + 600_000,
    )
    assert len(unk_sends) == 1  # Never blindly resent!
    assert r_u2["delivery_results"][0]["status"] == "unknown_frozen"

    # 4) In-flight send interleaving: last record confirmed via command WHILE send_fn is in flight!
    inter_root = tmp_path / "interleave_root"
    inter_root.mkdir()
    ev_i = _assignment_event(event_id="e-inter", symbol="NVDA", currency="USD", event_time_ms=fri_us_ms)
    inter_patches: list[dict[str, Any]] = []

    def send_with_concurrent_confirm(**kwargs):
        # Simulate another entry confirming the last record BEFORE send_fn returns message_id!
        prev_i = create_action_preview(
            account="lx", binding="futu:REAL:1001", action="confirm", event_ids=["e-inter"],
            channel="feishu", sender_id="ou_op", conversation_id="chat-other",
            runtime_root=inter_root, now_ms=fri_us_ms + 1500,
        )
        execute_action_preview(
            preview_id=prev_i["preview_id"], actor="ou_op", channel="feishu",
            sender_id="ou_op", conversation_id="chat-other", operation_id="op-concurrent-confirm",
            runtime_root=inter_root, now_ms=fri_us_ms + 1600,
        )
        return {"outcome": "sent", "message_id": "msg-delayed-1"}

    def patch_inter(**kwargs):
        inter_patches.append(kwargs)
        return {"outcome": "sent"}

    r_inter = run_assignment_cash_notifications(
        account="lx", binding="futu:REAL:1001", trade_events=[ev_i],
        send_fn=send_with_concurrent_confirm, patch_fn=patch_inter,
        runtime_root=inter_root, now_ms=fri_us_ms + 1000,
    )
    # Delayed sent receipt MUST NOT stay 'active' — it saved msg-delayed-1 and immediately patched to 'completed'!
    assert len(inter_patches) == 1
    assert inter_patches[0]["message_id"] == "msg-delayed-1"
    assert r_inter["delivery_results"][0]["card_state"] == "completed"

    # Pure domain check: PATCH in-flight mutation keeps patch_pending instead of falsely completing
    rec_patch = reconcile_patch_receipt(
        patched_rendered_fingerprint="fp-old",
        current_desired_rendered_fingerprint="fp-newer",
        all_terminal=True,
        outcome="sent",
    )
    assert rec_patch["card_state"] == "patch_pending"
    assert rec_patch["needs_followup_patch"] is True

    # 5) Unauthorized sender on Feishu card.action.trigger is rejected!
    unauth_resp = handle_feishu_payload(
        {
            "header": {"event_id": "evt-unauth-1", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_stranger"},
                "action": {"value": {"om_callback_kind": "assignment_reserve", "action": "confirm", "card_id": "c1", "card_version": 1}},
            },
        },
        allowed_senders="ou_authorized_only",
        bot_reply_options={"runtime_root": inter_root},
    )
    assert unauth_resp["ok"] is False
    assert unauth_resp["error"]["code"] == "PERMISSION_DENIED"

    # 6) Offline Feishu patch_message contract check (no real network)
    http_calls: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(feishu_transport, "with_tenant_token_retry", lambda _id, _sec, fn, **kw: fn("test-tenant-token"))
    patch_res = patch_message(
        app_id="cli_test",
        app_secret="sec_test",
        message_id="om_12345",
        content={"header": {"title": {"tag": "plain_text", "content": "done"}}},
        http_json_fn=lambda method, url, payload=None, **kw: (
            http_calls.append((method, url, payload)) or {"code": 0, "data": {"message_id": "om_12345"}}
        ),
    )
    assert len(http_calls) == 1
    assert http_calls[0][0] == "PATCH"
    assert http_calls[0][1].endswith("/open-apis/im/v1/messages/om_12345")
    assert patch_res["code"] == 0


# ---------------------------------------------------------------------------
# CE-07: Withdrawal flow ordering & mandatory refresh_cache=True
# ---------------------------------------------------------------------------


def test_ce07_withdrawal_force_refresh_auto_and_manual_settle(tmp_path: Path, monkeypatch):
    from datetime import timedelta
    from tests.test_withdrawal_reserve import FLOW, SOURCE

    now = datetime.now(timezone.utc)
    today_bj = (now + timedelta(hours=8)).date().isoformat()
    src_today = {**SOURCE, "flow_date": today_bj}
    flow_today = {**FLOW, "clearing_date": today_bj}
    balance_calls: list[dict[str, Any]] = []

    class FakeGateway:
        def get_account_balance(self, **kwargs):
            balance_calls.append(dict(kwargs))
            return [{
                "hk_cash": 90_000.0,
                "us_cash": 0.0,
                "cn_cash": 0.0,
                "pending_asset": 0.0,
                "currency": "CNH",
                "fund_assets": 0.0,
            }]

        def get_positions(self, **kwargs):
            return []

        def get_cash_flows(self, **kwargs):
            return [flow_today] if kwargs["clearing_date"] == today_bj else []

        def close(self):
            return None

    pm_client = SimpleNamespace(
        read_cash_flows=lambda **kwargs: {
            "schema_version": "portfolio.cash_flows.v1",
            "account": "lx",
            "source_identity": "pm.cash_flow",
            "complete": True,
            "records": [src_today],
            "row_errors": [],
            "freshness": {"status": "fresh", "trust_status": "trusted", "observed_at_utc": now.isoformat()},
        }
    )
    cfg = {
        "_resolved": {"market": "us"},
        "account_settings": {"lx": {"futu": {"account_id": "123", "host": "offline", "port": 11111, "trd_env": "REAL"}}},
    }
    from src.adapters.futu import portfolio_context as fpc
    from src.infrastructure import exchange_rates as fx_mod

    synthetic_fx = {
        "schema_version": "exchange_rates.v1",
        "rates": {"USDCNY": 7.0, "HKDCNY": 0.9},
        "observed_at_utc": now.isoformat(),
        "source": "synthetic_offline",
    }
    monkeypatch.setattr(
        fx_mod,
        "fetch_market_exchange_rates",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("offline test must not fetch network FX")),
    )
    monkeypatch.setattr(
        fx_mod,
        "get_exchange_rates_or_fetch_latest",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("offline test must not fetch network FX")),
    )
    monkeypatch.setattr(withdrawal_service, "database_path", lambda: tmp_path / "wd.sqlite3")
    monkeypatch.setattr(withdrawal_service, "resolve_portfolio_management_client", lambda _cfg, client=None: pm_client)
    monkeypatch.setattr(fpc, "build_ready_futu_broker_gateway", lambda *_a, **_k: FakeGateway())

    ctx = fetch_futu_portfolio_context(
        cfg=cfg,
        account="lx",
        persist_withdrawals=True,
        exchange_rate_observation=synthetic_fx,
        exchange_rate_cache_path=tmp_path / "rate_cache.json",
        write_cache=False,
    )
    assert not (tmp_path / "rate_cache.json").exists()
    assert ctx["withdrawal_reserve"]["status"] == "available"
    assert ctx["withdrawal_reserve"]["reserved_by_currency"] == {}
    # Force-refresh balance MUST pass refresh_cache=True!
    assert len(balance_calls) >= 2
    assert all(call.get("refresh_cache") is True for call in balance_calls)

    # Manual settle ALSO forces refresh_cache=True
    manual_calls: list[dict[str, Any]] = []

    class ManualGateway(FakeGateway):
        def get_account_balance(self, **kwargs):
            manual_calls.append(dict(kwargs))
            return super().get_account_balance(**kwargs)

    db_manual = tmp_path / "wd_manual.sqlite3"
    withdrawal_service.observe(
        cfg=cfg, account="lx", account_id="123", environment="REAL",
        gateway=SimpleNamespace(get_cash_flows=lambda **k: []),
        client=pm_client, path=db_manual, now=now,
    )
    gw = ManualGateway()
    prev = withdrawal_correction(
        cfg=cfg, account="lx", account_id="123", environment="REAL",
        gateway=gw, record_id="pm1", action="settle", flow_ids=["flow1"],
        reason="verified", actor="op", path=db_manual, client=pm_client, now=now,
    )
    assert not prev["applied"]
    assert all(c.get("refresh_cache") is True for c in manual_calls)
    assert len(manual_calls) >= 1


# ---------------------------------------------------------------------------
# CE-08: Account config determines broker; market token never filters broker; conflicts rejected
# ---------------------------------------------------------------------------


def test_ce08_account_broker_authority_and_conflict_rejection():
    cfg = {
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}},
            "lb": {"type": "longbridge", "longbridge": {"account_id": "LB1", "trd_env": "REAL"}},
        }
    }
    # market="us"/"hk" resolves to Futu broker ("富途") and records requested_market
    assert resolve_funds_account_broker(cfg, account="lx", requested_broker="us", allow_market_token=True) == ("富途", "us")
    assert resolve_funds_account_broker(cfg, account="lx", requested_broker="hk", allow_market_token=True) == ("富途", "hk")
    # Explicit broker="us" (allow_market_token=False) rejected!
    with pytest.raises(ValueError, match="market code"):
        resolve_funds_account_broker(cfg, account="lx", requested_broker="us", allow_market_token=False)
    # Account vs broker conflict rejected!
    with pytest.raises(ValueError, match="account_broker_conflict"):
        resolve_funds_account_broker(cfg, account="lx", requested_broker="长桥", allow_market_token=True)
    with pytest.raises(ValueError, match="account_broker_conflict"):
        resolve_funds_account_broker(cfg, account="lb", requested_broker="富途", allow_market_token=True)


# ---------------------------------------------------------------------------
# CE-09: Known zero Put occupancy (0.0) vs unknown (None)
# ---------------------------------------------------------------------------


def test_ce09_known_zero_put_occupancy_vs_unknown(tmp_path: Path, monkeypatch):
    import src.application.cash_headroom_query as q

    cfg = {
        "_resolved": {"market": "us"},
        "account_settings": {"lx": {"futu": {"account_id": "1001", "trd_env": "REAL"}}},
        "portfolio": {"source": "futu", "base_currency": "CNY"},
    }
    p_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 10_000.0},
            "cash_gross_by_currency": {"USD": 10_000.0},
            "source_observed_at": datetime.now(timezone.utc).isoformat(),
        },
        account="lx",
        account_id="1001",
    )
    from types import SimpleNamespace
    import src.application.portfolio_context_service as pcs
    monkeypatch.setattr(
        pcs,
        "require_broker_portfolio_port",
        lambda *_a, **_k: SimpleNamespace(broker_id="futu", fetch_portfolio_context=lambda **_kw: p_ctx),
    )
    monkeypatch.setattr(q, "_read_assignment_reserve_snapshot_readonly", lambda **_k: (None, None, None))
    monkeypatch.setattr(q, "_load_option_position_records", lambda *_a, **_k: ([], {"snapshot_status": "trusted"}))
    monkeypatch.setattr(
        q,
        "build_option_positions_context",
        lambda *_a, **_k: {
            "decision_snapshot_status": "trusted",
            "cash_secured_by_symbol_by_ccy": {},
            "cash_secured_total_by_ccy": {},
        },
    )
    res_zero = q.query_sell_put_cash(
        account="lx", market="us", runtime_config=cfg, out_dir=tmp_path / "s1",
        base_dir=tmp_path, output_format="json", no_exchange_rates=True, write_cache=False,
    )
    assert res_zero["market"] == "富途"
    assert res_zero["requested_market"] == "us"
    assert res_zero["cash_secured_used_usd"] == 0.0
    assert res_zero["cash_secured_used_cny"] == 0.0
    assert res_zero["cash_free_usd"] == 10_000.0

    # Untrusted/missing ledger -> None (unknown, never 0.0!)
    def _fail_ledger(*_a, **_k):
        raise OSError("ledger offline")

    monkeypatch.setattr(q, "_load_option_position_records", _fail_ledger)
    res_unknown = q.query_sell_put_cash(
        account="lx", market="us", runtime_config=cfg, out_dir=tmp_path / "s2",
        base_dir=tmp_path, output_format="json", no_exchange_rates=True, write_cache=False,
    )
    assert res_unknown["cash_secured_used_usd"] is None
    assert res_unknown["cash_secured_used_cny"] is None
    assert res_unknown["cash_free_usd"] is None
    assert res_unknown["assessment"]["status"] == "unable"


# ---------------------------------------------------------------------------
# CE-10: Decimal exact whole-contract boundary (2.20 x 100 = 220)
# ---------------------------------------------------------------------------


def test_ce10_exact_decimal_whole_contract_boundary():
    assert exact_put_contract_requirement(2.20, 100) == Decimal("220.00")
    assert exact_whole_contracts_affordable(220.0, Decimal("220.00")) == 1
    assert exact_whole_contracts_affordable(219.99, Decimal("220.00")) == 0
    assert exact_put_contract_requirement(2.20, None) is None

    cap_exact = compute_sell_put_cash_capacity(
        cash_required_native=float(exact_put_contract_requirement(2.20, 100)),
        cash_free_effective_native=220.0,
        cash_native_currency="USD",
    )
    assert cap_exact.max_new_contracts == 1
    assert cap_exact.accepted is True

    cap_short = compute_sell_put_cash_capacity(
        cash_required_native=float(exact_put_contract_requirement(2.20, 100)),
        cash_free_effective_native=219.99,
        cash_native_currency="USD",
    )
    assert cap_short.max_new_contracts == 0
    assert cap_short.accepted is False

    # Also end-to-end through sell_put_opening_capacity with strike=2.20, multiplier=100
    p_exact = cash_portfolio(
        {
            "cash_by_currency": {"USD": 220.0},
            "cash_gross_by_currency": {"USD": 220.0},
            "option_ctx": {
                "decision_snapshot_status": "trusted",
                "cash_secured_by_symbol_by_ccy": {},
                "cash_secured_total_by_ccy": {},
            },
        },
        account="lx",
        account_id="1001",
    )
    end_ok = sell_put_opening_capacity(
        symbol="TEST", strike=2.20, multiplier=100, currency="USD",
        portfolio_ctx=p_exact, exchange_rate_converter=_converter(),
    )
    assert end_ok["put_cash_required"] == 220.0
    assert end_ok["put_cash_capacity_available"] is True
    assert exact_whole_contracts_affordable(end_ok["put_cash_free"], end_ok["put_cash_required"]) == 1


# ---------------------------------------------------------------------------
# CE-11: Longbridge isolation & non-regression
# ---------------------------------------------------------------------------


def test_ce11_longbridge_unaffected_by_futu_assignment_and_withdrawal_reserves(tmp_path: Path):
    from src.application.portfolio_context_service import (
        assignment_cash_reserve_is_usable,
        withdrawal_reserve_is_usable,
    )

    lb_ctx = {
        "portfolio_source_name": "longbridge",
        "cash_by_currency": {"USD": 15_000.0},
    }
    assert withdrawal_reserve_is_usable(lb_ctx) is True
    assert assignment_cash_reserve_is_usable(lb_ctx) is True
    # Local verifiers are no-ops for Longbridge
    assert verify_current_assignment_reserves_local(
        account="lb", context=lb_ctx, runtime_root=tmp_path,
    ) is None
    assert withdrawal_service.verify_current_withdrawal_state_local(
        account="lb", context=lb_ctx, runtime_root=tmp_path,
    ) is None


# ---------------------------------------------------------------------------
# Regression Suite for Code Review R1 Findings (F01 - F12)
# ---------------------------------------------------------------------------


def _seed_sqlite_ledger_with_assignment(
    tmp_path: Path,
    *,
    account: str = "lx",
    event_id: str = "e_asgn_1",
    symbol: str = "US.AAPL",
    strike: float = 100.0,
    contracts: int = 1,
    multiplier: int = 100,
    currency: str = "USD",
    option_fee: float = 0.0,
    stock_fee: float | None = None,
    clearing_date: str | None = "2026-12-22",
) -> tuple[Path, Path, Any]:
    """Create a real isolated SQLite ledger at canonical LEDGER_DB_RELATIVE_PATH with a Short Put assignment."""
    from src.application.ledger.api import LEDGER_DB_RELATIVE_PATH, refresh_position_lot_projection
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    db_path = (tmp_path / LEDGER_DB_RELATIVE_PATH).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    data_cfg = tmp_path / "data_config.json"
    data_cfg.write_text(
        json.dumps({"option_positions_sqlite": str(db_path)}),
        encoding="utf-8",
    )
    repo = SQLiteOptionPositionsRepository(db_path)
    lot_id = f"lot_{event_id}"
    ck = ContractKey.from_values(
        broker="futu",
        account=account,
        underlying_symbol=symbol,
        option_type="put",
        strike=strike,
        expiration_ymd="2026-12-19",
    )
    open_ev = TradeEvent(
        event_id=f"{event_id}_open",
        event_type="open",
        event_time_ms=1_797_600_000_000,
        contract_key=ck,
        contracts=contracts,
        price=2.0,
        currency=currency,
        source="test",
        multiplier=multiplier,
        lot_id=lot_id,
        raw_payload={"fields": {"side": "short", "multiplier": multiplier}},
    )
    stock_settlement: dict[str, Any] = {
        "side": "buy",
        "shares": contracts * multiplier,
        "price": strike,
        "currency": currency,
        "market": "HK" if currency == "HKD" else "US",
        "clearing_date": clearing_date,
    }
    if stock_fee is not None:
        stock_settlement["fees"] = stock_fee
        stock_settlement["fee_provenance"] = {
            "basis": "actual",
            "amount": str(stock_fee),
            "currency": currency,
            "fee_details_sha256": f"sha_{event_id}_{stock_fee}",
        }
    asgn_ev = TradeEvent(
        event_id=event_id,
        event_type="assignment",
        event_time_ms=1_797_800_000_000,
        contract_key=ck,
        contracts=contracts,
        price=0.0,
        fees=option_fee,
        currency=currency,
        source="option_lifecycle_decision",
        multiplier=multiplier,
        lot_id=lot_id,
        target_lot_id=lot_id,
        raw_payload={
            "fields": {"side": "short", "multiplier": multiplier, "currency": currency},
            "target_lot_id": lot_id,
            "fee_provenance": {"basis": "actual", "amount": str(option_fee), "source": "lifecycle.assignment"},
            "stock_settlement": stock_settlement,
        },
    )
    repo.upsert_trade_event(open_ev)
    repo.upsert_trade_event(asgn_ev)
    refresh_position_lot_projection(repo)
    return db_path, data_cfg, repo


def test_f01_futu_bucket3_attached_and_missing_fails_closed(tmp_path: Path):
    """F01: Futu contexts fail closed when assignment_cash_reserve is missing; real attachment binds ledger."""
    from src.application.assignment_cash_reserve_bridge import attach_futu_assignment_cash_reserve
    from src.application.portfolio_context_service import assignment_cash_reserve_is_usable
    from src.application.ledger.wheel_capacity import build_shared_cash_capacity_fact

    # Missing assignment_cash_reserve on Futu MUST fail closed (NOT treated as zero!).
    futu_missing = cash_portfolio(
        {"cash_by_currency": {"USD": 20_000.0}, "cash_gross_by_currency": {"USD": 20_000.0}},
        account="lx",
        account_id="1001",
    )
    futu_missing.pop("assignment_cash_reserve", None)
    assert assignment_cash_reserve_is_usable(futu_missing) is False
    with pytest.raises(ValueError, match="assignment cash reserve missing"):
        verify_current_assignment_reserves_local(
            account="lx",
            context=futu_missing,
            runtime_root=tmp_path,
        )
    fact_missing = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=futu_missing,
        option_context={
            "context_status": "available",
            "decision_snapshot_status": "trusted",
            "cash_secured_by_symbol_by_ccy": {},
            "cash_secured_total_by_ccy": {},
        },
        wheel_read_model={"wheel_branches": []},
        fx_snapshot={"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}},
    )
    assert fact_missing["status"] == "unavailable"
    assert fact_missing["reason"] == "assignment_cash_reserve_unavailable"

    # Real SQLite ledger with Short Put assignment -> attach_futu_assignment_cash_reserve binds Bucket 3!
    _db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_f01", strike=100.0, contracts=1,
    )
    attached = attach_futu_assignment_cash_reserve(
        context=futu_missing,
        account="lx",
        data_config=data_cfg,
        base=tmp_path,
        runtime_root=tmp_path,
        persist=False,
    )
    assert assignment_cash_reserve_is_usable(attached) is True
    assert attached["reserve_runtime_root"] == str(tmp_path.resolve())
    assert attached["assignment_cash_reserve"]["status"] == "available"
    assert attached["assignment_cash_reserve"]["reserved_by_currency"] == {"USD": 10_000.0}
    assert attached["assignment_cash_reserve"]["bootstrap_status"] == "uninitialized_conservative"


def test_f02_sell_put_batch_and_scalar_parity_and_live_runtime_root(tmp_path: Path):
    """F02: Batch enrich_sell_put_candidates_with_cash matches scalar on Bucket 3, blocked ccy, and live root."""
    import pandas as pd
    from src.application.sell_put_cash import enrich_sell_put_candidates_with_cash

    conv = _converter()
    option_ctx = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": "fp-f02",
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
    }
    portfolio_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 10_000.0},
            "cash_gross_by_currency": {"USD": 10_000.0},
            "assignment_cash_reserve": {
                "status": "available",
                "reason": "ok",
                "reserved_by_currency": {"USD": 10_000.0},
                "blocked_currencies": [],
            },
            "option_ctx": option_ctx,
        },
        account="lx",
        account_id="1001",
    )
    df = pd.DataFrame(
        [{"symbol": "US.AAPL", "strike": 100.0, "multiplier": 100, "currency": "USD"}]
    )

    # 1) USD 10,000 cash - USD 10,000 assignment reserve = 0 free -> BOTH scalar and batch MUST give 0 contracts!
    scalar = sell_put_opening_capacity(
        symbol="US.AAPL",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=portfolio_ctx,
        exchange_rate_converter=conv,
    )
    batch = enrich_sell_put_candidates_with_cash(
        df_labeled=df.copy(),
        symbol="US.AAPL",
        portfolio_ctx=portfolio_ctx,
        exchange_rate_converter=conv,
    )
    assert scalar["put_cash_free"] == 0.0
    assert scalar["max_new_contracts"] == 0
    assert float(batch["cash_free_effective_native"].iloc[0]) == 0.0
    assert int(batch["max_new_contracts"].iloc[0]) == 0

    # 2) USD in assignment blocked_currencies -> BOTH scalar and batch MUST block (0 contracts)!
    portfolio_blocked = deepcopy(portfolio_ctx)
    portfolio_blocked["assignment_cash_reserve"] = {
        "status": "available",
        "reason": "ok",
        "reserved_by_currency": {},
        "blocked_currencies": ["USD"],
    }
    scalar_b = sell_put_opening_capacity(
        symbol="US.AAPL",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=portfolio_blocked,
        exchange_rate_converter=conv,
    )
    batch_b = enrich_sell_put_candidates_with_cash(
        df_labeled=df.copy(),
        symbol="US.AAPL",
        portfolio_ctx=portfolio_blocked,
        exchange_rate_converter=conv,
    )
    assert scalar_b["put_cash_capacity_available"] is False
    assert int(batch_b["max_new_contracts"].iloc[0]) == 0
    assert pd.isna(batch_b["cash_free_effective_native"].iloc[0])

    # 3) Cross-root mismatch via explicit live runtime_root -> batch fails closed (0 contracts)!
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()
    portfolio_cross = deepcopy(portfolio_ctx)
    portfolio_cross["reserve_runtime_root"] = str(root_a)
    portfolio_cross["assignment_cash_reserve"] = {
        "status": "available",
        "reason": "ok",
        "binding": "futu:REAL:1001",
        "state_fingerprint": "fp-root-a",
        "reserved_by_currency": {},
        "blocked_currencies": [],
    }
    batch_cross = enrich_sell_put_candidates_with_cash(
        df_labeled=df.copy(),
        symbol="US.AAPL",
        portfolio_ctx=portfolio_cross,
        exchange_rate_converter=conv,
        runtime_root=root_b,
    )
    assert int(batch_cross["max_new_contracts"].iloc[0]) == 0
    assert batch_cross["cash_secured_unavailable_reason"].iloc[0] == "cash_position_snapshot_mismatch"


def test_f03_wheel_l003_layered_cash_isolation_matches_sell_put():
    """F03: Wheel preserves layered native + negative aggregate cash during L003 single-currency isolation."""
    import pandas as pd
    from src.application.ledger.wheel_capacity import build_shared_cash_capacity_fact
    from src.application.sell_put_cash import enrich_sell_put_candidates_with_cash

    conv = _converter()
    # HKD blocked; USD native=220; CNY native=+7000; CNY aggregate=-7000 (merged CNY=0); USDCNY=7; target 2.20*100=220.
    # Under L003 isolation: cannot borrow CNY +7000, MUST deduct CNY aggregate -7000 (-1000 USD) -> 0 contracts!
    option_ctx = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": "fp-f03",
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
    }
    portfolio_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 220.0, "CNY": 0.0, "HKD": 0.0},
            "cash_native_by_currency": {"USD": 220.0, "CNY": 7000.0, "HKD": 0.0},
            "cash_native_effective_by_currency": {"USD": 220.0, "CNY": 7000.0, "HKD": 0.0},
            "cash_aggregate_total_by_display_currency": {"CNY": -7000.0},
            "assignment_cash_reserve": {
                "status": "available",
                "reason": "ok",
                "reserved_by_currency": {},
                "blocked_currencies": ["HKD"],
            },
            "option_ctx": option_ctx,
        },
        account="lx",
        account_id="1001",
    )
    # 1) Scalar sell-put -> 0 contracts
    scalar = sell_put_opening_capacity(
        symbol="US.TEST", strike=2.20, multiplier=100, currency="USD",
        portfolio_ctx=portfolio_ctx, exchange_rate_converter=conv,
    )
    assert scalar["put_cash_capacity_available"] is False

    # 2) Batch sell-put -> 0 contracts
    df = pd.DataFrame([{"symbol": "US.TEST", "strike": 2.20, "multiplier": 100, "currency": "USD"}])
    batch = enrich_sell_put_candidates_with_cash(
        df_labeled=df, symbol="US.TEST", portfolio_ctx=portfolio_ctx, exchange_rate_converter=conv,
    )
    assert int(batch["max_new_contracts"].iloc[0]) == 0

    # 3) Wheel capacity -> MUST ALSO preserve aggregate_cash_by_currency and grant 0 contracts!
    fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=portfolio_ctx,
        option_context=option_ctx,
        wheel_read_model={"wheel_branches": []},
        fx_snapshot={"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}},
    )
    assert fact["status"] == "partial"
    assert fact["aggregate_cash_by_currency"] == {"CNY": -7000.0}
    assert fact["cash_by_currency"] == {"USD": 220.0, "CNY": 7000.0, "HKD": 0.0}
    wheel_res = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact,
        ordinary_put_claims=[],
        active_wheel_put_intents=[],
        wheel_put_claims=[
            {
                "claim_id": "w_l003",
                "account": "lx",
                "symbol": "US.TEST",
                "wheel_branch_id": "b_l003",
                "currency": "USD",
                "strike": 2.20,
                "multiplier": 100,
                "requested_contracts": 1,
            }
        ],
        convert_currency=lambda amt, src, dst: conv.convert(amt, from_ccy=src, to_ccy=dst),
    )
    assert wheel_res["allocations"][0]["granted_contracts"] == 0
    assert wheel_res["allocations"][0]["allocation_status"] != "allocated"


def test_f04_cash_headroom_query_strictly_readonly_and_fails_closed_on_error(tmp_path: Path, monkeypatch):
    """F04: query_sell_put_cash never writes ledger, treats read failures as unavailable, and catches end drift."""
    import src.application.cash_headroom_query as q

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_f04", strike=100.0, contracts=1,
    )
    cfg = {
        "_resolved": {"market": "us"},
        "account_settings": {"lx": {"futu": {"account_id": "1001", "trd_env": "REAL"}}},
        "portfolio": {"source": "futu", "base_currency": "CNY"},
    }
    base_portfolio = cash_portfolio(
        {"cash_by_currency": {"USD": 20_000.0}, "cash_gross_by_currency": {"USD": 20_000.0}},
        account="lx",
        account_id="1001",
    )
    base_portfolio.pop("assignment_cash_reserve", None)

    monkeypatch.setattr(q, "load_account_portfolio_context", lambda **_: deepcopy(base_portfolio))
    # 1) Normal read-only query deducts USD 10,000 assignment reserve without creating reserve DB or writing ledger!
    mtime_before = db_path.stat().st_mtime_ns
    res = q.query_sell_put_cash(
        account="lx",
        data_config=data_cfg,
        output_format="json",
        base_dir=tmp_path,
        runtime_config=cfg,
        write_cache=False,
        no_exchange_rates=True,
    )
    assert res["assignment_cash_reserve"]["status"] == "available"
    assert res["assignment_cash_reserve"]["reserved_by_currency"] == {"USD": 10_000.0}
    assert res["cash_free_usd"] == 10_000.0
    assert db_path.stat().st_mtime_ns == mtime_before
    assert not assignment_db_path(tmp_path).exists()

    # 2) Missing/unreadable ledger DB MUST fail closed as unavailable (NEVER treated as 0)!
    missing_root = tmp_path / "missing_root"
    missing_root.mkdir()
    missing_cfg = missing_root / "data_config.json"
    missing_cfg.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setattr(q, "_load_option_position_records", lambda *_a, **_k: ([], {"snapshot_status": "trusted"}))
    res_missing = q.query_sell_put_cash(
        account="lx",
        data_config=missing_cfg,
        output_format="json",
        base_dir=missing_root,
        runtime_config=cfg,
        write_cache=False,
        no_exchange_rates=True,
    )
    assert res_missing["assignment_cash_reserve"]["status"] == "unavailable"
    assert res_missing["assessment"]["status"] == "unable"
    assert res_missing["cash_free_usd"] is None


def test_f05_scheduled_tick_notification_wiring_and_zero_pending_patch_sweep(tmp_path: Path):
    """F05: Scheduled tick flow wires persist=True baseline, read-only broker evidence, and 0-pending PATCH sweep."""
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo
    from src.application.tick_notification_flow import (
        TickNotificationRequest,
        run_scheduled_assignment_cash_notifications,
    )

    _db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_f05", strike=50.0, contracts=1, clearing_date="2026-12-22",
    )
    cfg_path = tmp_path / "config.us.json"
    cfg = {
        "_resolved": {"market": "us"},
        "notifications": {"enabled": True, "provider": "feishu_app", "channel": "feishu", "target": "ou_user"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    sent: list[dict[str, Any]] = []
    patched: list[dict[str, Any]] = []
    evidence_calls: list[dict[str, Any]] = []

    class FakeEvidenceGateway:
        def get_cash_flows(self, **kwargs):
            evidence_calls.append(kwargs)
            return [{"cashflow_id": "cf1", "cashflow_amount": -5000.0}]

    req = TickNotificationRequest(
        base=tmp_path,
        repo_root=tmp_path,
        cfg_path=cfg_path,
        state_path=tmp_path / "state.json",
        scheduler_schedule_key="schedule",
        base_cfg=cfg,
        run_id="run-f05",
        runlog=SimpleNamespace(safe_event=lambda *_a, **_k: None),
        results=[],
        tick_metrics={},
        no_send=False,
        bj_tz=ZoneInfo("Asia/Shanghai"),
        audit_helper=SimpleNamespace(audit=lambda *_a, **_k: None),
        vpy=Path("python"),
        account_ids=("lx",),
        trigger_kind="scheduled",
    )

    # no_send=True MUST NOT send or create reserve DB
    req_nosend = TickNotificationRequest(**{**req.__dict__, "no_send": True})
    assert run_scheduled_assignment_cash_notifications(
        req_nosend,
        send_fn=lambda **k: sent.append(k) or {"outcome": "sent", "message_id": "m0"},
        patch_fn=lambda **k: patched.append(k) or {"outcome": "sent"},
    ) == []
    assert not sent

    # Scheduled run establishes durable baseline, collects read-only broker evidence, and sends first card!
    outcomes = run_scheduled_assignment_cash_notifications(
        req,
        send_fn=lambda **k: sent.append(k) or {"outcome": "sent", "message_id": "m_f05_1"},
        patch_fn=lambda **k: patched.append(k) or {"outcome": "sent"},
        evidence_gateway=FakeEvidenceGateway(),
        now_ms=1_797_900_000_000,
    )
    assert len(outcomes) == 1
    assert outcomes[0]["status"] == "ok"
    assert len(sent) == 1
    assert len(evidence_calls) == 1

    # Confirm the only pending record with failing PATCH -> 0 pending left, card stays patch_pending!
    card_id = outcomes[0]["delivery_results"][0]["card_id"]
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        st = read_assignment_state(conn, "lx")
    rec = st["records"]["e_f05"]
    execute_card_action(
        card_id=card_id,
        card_version=1,
        action="confirm",
        event_ids=["e_f05"],
        expected_versions={"e_f05": rec["state_version"]},
        expected_evidence_fingerprints={"e_f05": rec["evidence_fingerprint"]},
        actor="ou_admin",
        operation_id="op-confirm-f05",
        runtime_root=tmp_path,
        now_ms=1_797_900_001_000,
    )

    # Next scheduled tick with 0 pending records STILL sweeps and completes the original card PATCH!
    outcomes2 = run_scheduled_assignment_cash_notifications(
        req,
        send_fn=lambda **k: sent.append(k) or {"outcome": "sent", "message_id": "m_unexpected"},
        patch_fn=lambda **k: patched.append(k) or {"code": 0},
        now_ms=1_797_900_500_000,
    )
    assert len(patched) == 1
    assert outcomes2[0]["patch_results"][0]["card_state"] == "completed"
    assert len(sent) == 1  # no duplicate send


def test_f06_bot_commands_real_parse_and_execute_explicit_control(tmp_path: Path, monkeypatch):
    """F06: Real parse_bot_control_command -> execute_explicit_control lifecycle for assignment-reserve."""
    from src.application.bot.control.command_parser import parse_bot_control_command
    from src.application.bot.control.contracts import BotInboundRequest
    from src.application.bot.control.inbound_control import execute_explicit_control
    from src.application.bot.control.operation_store import InboundOperationStore

    _db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_f06", strike=80.0, contracts=1,
    )
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(
        json.dumps(
            {
                "_generated": {
                    "schema_version": "1.0",
                    "generator": "options-monitor",
                    "source_format": "yaml",
                    "market": "us",
                },
                "_resolved": {
                    "source_format": "yaml",
                    "market": "us",
                    "runtime_schema": "config-json-v1",
                },
                "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
                "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
            }
        ),
        encoding="utf-8",
    )
    # Seed persisted reserve state so list/preview/confirm/cancel work on real records.
    from src.application.ledger.api import read_coherent_ledger_assignment_snapshot

    snap = read_coherent_ledger_assignment_snapshot(_db_path, account="lx", use_writer_lock=False)
    observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=snap["trade_events"],
        ledger_watermark=snap["ledger_watermark"],
        runtime_root=tmp_path,
        persist=True,
        now_ms=1_797_900_000_000,
    )

    monkeypatch.setenv("OM_INBOUND_OPERATIONS_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_TRADE_WRITE_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_ADMIN_OPEN_IDS", "feishu:ou_admin")
    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-f06-hmac-secret-0123456789abcdef")

    store = InboundOperationStore(tmp_path / "inbound_audit.sqlite3")

    def _req(text: str, *, sender_id: str = "ou_admin") -> BotInboundRequest:
        return BotInboundRequest(
            channel="feishu",
            sender_id=sender_id,
            conversation_id="chat-f06",
            text=text,
            config_path=str(cfg_path),
            config_key="us",
            reply_context={"runtime_root": str(tmp_path)},
        )

    # 1) /assignment-reserve lx list
    cmd_list = parse_bot_control_command("/assignment-reserve lx list")
    assert cmd_list is not None
    res_list = execute_explicit_control(
        cmd_list, request=_req("/assignment-reserve lx list"), command_id="in_list_1", operation_store=store,
    )
    assert res_list.ok is True
    assert "e_f06" in res_list.response_text

    # 2) /assignment-reserve lx preview-confirm e_f06 -> /cancel assignment-reserve <id> -> replay confirm REJECTED!
    cmd_prev1 = parse_bot_control_command("/assignment-reserve lx preview-confirm e_f06")
    res_prev1 = execute_explicit_control(
        cmd_prev1, request=_req("/assignment-reserve lx preview-confirm e_f06"), command_id="in_prev_cancel", operation_store=store,
    )
    assert res_prev1.ok is True
    assert res_prev1.result["data"]["status"] == "previewed"

    cmd_cancel = parse_bot_control_command("/cancel assignment-reserve in_prev_cancel")
    res_cancel = execute_explicit_control(
        cmd_cancel, request=_req("/cancel assignment-reserve in_prev_cancel"), command_id="in_cancel_1", operation_store=store,
    )
    assert res_cancel.ok is True
    assert res_cancel.result["data"]["status"] == "cancelled"

    cmd_replay_cancelled = parse_bot_control_command("/confirm assignment-reserve in_prev_cancel")
    with pytest.raises(Exception, match="不能重复|已取消|cancelled"):
        execute_explicit_control(
            cmd_replay_cancelled,
            request=_req("/confirm assignment-reserve in_prev_cancel"),
            command_id="in_conf_after_cancel",
            operation_store=store,
        )

    # 3) Preview -> confirm -> idempotent replay!
    res_prev2 = execute_explicit_control(
        cmd_prev1, request=_req("/assignment-reserve lx preview-confirm e_f06"), command_id="in_prev_ok", operation_store=store,
    )
    assert res_prev2.ok is True
    cmd_conf = parse_bot_control_command("/confirm assignment-reserve in_prev_ok")
    res_conf = execute_explicit_control(
        cmd_conf, request=_req("/confirm assignment-reserve in_prev_ok"), command_id="in_conf_ok", operation_store=store,
    )
    assert res_conf.ok is True
    assert res_conf.result["data"]["status"] == "applied"
    assert res_conf.result["data"]["result"]["summary"]["reserved_by_currency"] == {}

    # Exact idempotent replay returns ok=True & idempotent_replay=True
    res_idem = execute_explicit_control(
        cmd_conf, request=_req("/confirm assignment-reserve in_prev_ok"), command_id="in_conf_idem", operation_store=store,
    )
    assert res_idem.ok is True
    assert res_idem.result["data"]["idempotent_replay"] is True

    # 4) Tampered signature rejected!
    res_prev3 = execute_explicit_control(
        parse_bot_control_command("/assignment-reserve lx preview-undo e_f06"),
        request=_req("/assignment-reserve lx preview-undo e_f06"),
        command_id="in_prev_tamper",
        operation_store=store,
    )
    assert res_prev3.ok is True
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE inbound_pending_operations SET signature = 'deadbeef' WHERE operation_id = 'in_prev_tamper'")
        conn.commit()
    with pytest.raises(Exception, match="signature|签名|invalid|tamper|HMAC|校验"):
        execute_explicit_control(
            parse_bot_control_command("/confirm assignment-reserve in_prev_tamper"),
            request=_req("/confirm assignment-reserve in_prev_tamper"),
            command_id="in_conf_tamper",
            operation_store=store,
        )


def test_f07_card_and_command_enforce_admin_auth_binding_and_fresh_ledger(tmp_path: Path, monkeypatch):
    """F07: Read-only allowlist user rejected; physical account switch rejected; unsynced ledger fee backfill rejected."""
    from src.application.bot.control.operation_policy import InboundOperationPolicy

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_f07", strike=100.0, contracts=1, option_fee=0.0,
    )
    from src.application.ledger.api import read_coherent_ledger_assignment_snapshot

    snap = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)
    binding = "futu:REAL:1001"
    run = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=snap["trade_events"],
        ledger_watermark=snap["ledger_watermark"],
        send_fn=lambda **_: {"outcome": "sent", "message_id": "m_f07"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=1_797_900_000_000,
    )
    card_id = run["delivery_results"][0]["card_id"]
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        rec = read_assignment_state(conn, "lx")["records"]["e_f07"]

    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-f07-hmac-secret-0123456789abcdef")
    admin_policy = InboundOperationPolicy(
        operations_enabled=True,
        trade_write_enabled=True,
        symbol_write_enabled=False,
        upgrade_write_enabled=False,
        model_write_enabled=False,
        monitor_run_enabled=False,
        admin_senders=("feishu:ou_admin",),
    )
    cb_val = {
        "account": "lx",
        "card_id": card_id,
        "card_version": 1,
        "action": "confirm",
        "event_ids": ["e_f07"],
        "expected_versions": {"e_f07": rec["state_version"]},
        "expected_evidence_fingerprints": {"e_f07": rec["evidence_fingerprint"]},
    }

    # 1) Read-only user who IS in allowed_senders (or wildcard '*') but NOT admin -> REJECTED!
    with pytest.raises(PermissionError, match="PERMISSION_DENIED"):
        handle_assignment_card_callback(
            callback_value=cb_val,
            sender_id="ou_readonly",
            allowed_senders="*",
            operation_id="op-ro-click",
            operation_policy=admin_policy,
            runtime_root=tmp_path,
        )

    # 2) Physical account switched in current config -> REJECTED!
    with pytest.raises(ValueError, match="assignment_reserve_binding_mismatch"):
        handle_assignment_card_callback(
            callback_value=cb_val,
            sender_id="ou_admin",
            allowed_senders="ou_admin",
            operation_id="op-wrong-binding",
            operation_policy=admin_policy,
            expected_binding="futu:REAL:9999",
            runtime_root=tmp_path,
        )

    # 3) Ledger fee backfill occurred BEFORE reserve store synced -> REJECTED as stale!
    updated_events = deepcopy(snap["trade_events"])
    for ev in updated_events:
        if ev.get("event_id") == "e_f07":
            ev["fees"] = 12.5
            ev.setdefault("raw_payload", {})["fee_provenance"] = {
                "basis": "actual",
                "currency": "USD",
                "fee_details_sha256": "new-fee-sha",
            }
    with pytest.raises(ValueError, match="assignment_ledger_fact_stale"):
        handle_assignment_card_callback(
            callback_value=cb_val,
            sender_id="ou_admin",
            allowed_senders="ou_admin",
            operation_id="op-stale-ledger",
            operation_policy=admin_policy,
            expected_binding=binding,
            ledger_trade_events=updated_events,
            runtime_root=tmp_path,
        )


def test_f08_real_scheduled_market_day_status_settlement_dates():
    """F08: Real scheduled_market_day_status string contract works for US T+1, HK T+2, weekends, holidays, half-days."""
    from domain.domain.assignment_cash_reserve import compute_expected_settlement_date
    from src.application.scheduled_market_calendar import scheduled_market_day_status

    # Monday 2026-12-21: US T+1 -> Tue 2026-12-22; HK T+2 -> Wed 2026-12-23
    us_date, us_src = compute_expected_settlement_date(
        event_time_ms=0,
        origin_market="US",
        stock_settlement={"trade_date": "2026-12-21"},
        market_day_status_fn=scheduled_market_day_status,
    )
    assert (us_date, us_src) == ("2026-12-22", "market_calendar_t1")

    hk_date, hk_src = compute_expected_settlement_date(
        event_time_ms=0,
        origin_market="HK",
        stock_settlement={"trade_date": "2026-12-21"},
        market_day_status_fn=scheduled_market_day_status,
    )
    assert (hk_date, hk_src) == ("2026-12-23", "market_calendar_t2")

    # Friday 2026-12-18 skips weekend: US T+1 -> Mon 2026-12-21; HK T+2 -> Tue 2026-12-22
    us_fri, _ = compute_expected_settlement_date(
        event_time_ms=0,
        origin_market="US",
        stock_settlement={"trade_date": "2026-12-18"},
        market_day_status_fn=scheduled_market_day_status,
    )
    assert us_fri == "2026-12-21"
    hk_fri, _ = compute_expected_settlement_date(
        event_time_ms=0,
        origin_market="HK",
        stock_settlement={"trade_date": "2026-12-18"},
        market_day_status_fn=scheduled_market_day_status,
    )
    assert hk_fri == "2026-12-22"

    # Explicit clearing_date takes priority over calendar
    clr_date, clr_src = compute_expected_settlement_date(
        event_time_ms=0,
        origin_market="HK",
        stock_settlement={"trade_date": "2026-12-21", "clearing_date": "2026-12-24"},
        market_day_status_fn=scheduled_market_day_status,
    )
    assert (clr_date, clr_src) == ("2026-12-24", "clearing_date")

    # Unknown status fails closed -> (None, "unavailable")
    unk_date, unk_src = compute_expected_settlement_date(
        event_time_ms=0,
        origin_market="US",
        stock_settlement={"trade_date": "2026-12-21"},
        market_day_status_fn=lambda **_k: "unknown",
    )
    assert (unk_date, unk_src) == (None, "unavailable")


def test_f09_per_event_overdue_markers_and_inflight_evidence_snapshot(tmp_path: Path):
    """F09: Overdue on A does NOT consume B's unique overdue_once reminder on the same merged card."""
    binding = "futu:REAL:1001"
    events = [
        _assignment_event(
            event_id="eA",
            symbol="US.AAPL",
            strike=100.0,
            stock_settlement={
                "side": "buy",
                "shares": 100,
                "price": 100.0,
                "currency": "USD",
                "clearing_date": "2026-12-18",
            },
            event_time_ms=int(datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc).timestamp() * 1000),
        ),
        _assignment_event(
            event_id="eB",
            symbol="US.MSFT",
            strike=200.0,
            stock_settlement={
                "side": "buy",
                "shares": 100,
                "price": 200.0,
                "currency": "USD",
                "clearing_date": "2026-12-21",
            },
            event_time_ms=int(datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc).timestamp() * 1000),
        ),
    ]
    sent_log: list[dict[str, Any]] = []

    def send_fn(**kwargs):
        sent_log.append(kwargs)
        return {"outcome": "sent", "message_id": f"m_{len(sent_log)}"}

    dec20 = int(datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc).timestamp() * 1000)
    dec22 = int(datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc).timestamp() * 1000)

    # 1) Dec 20 first run: initial card for [eA, eB]
    r1 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=send_fn, patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=dec20,
    )
    assert r1["delivery_results"][0]["trigger_kind"] == "initial"

    # 2) Dec 20 second run: ONLY eA is overdue -> overdue_once triggered ONLY for eA!
    r2 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=send_fn, patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=dec20 + 60_000,
    )
    assert r2["delivery_results"][0]["trigger_kind"] == "overdue_once"
    assert r2["delivery_results"][0]["trigger_event_ids"] == ["eA"]

    # 3) Dec 22 run: eB is NOW overdue and MUST still get its own overdue_once alert!
    r3 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=send_fn, patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=dec22,
    )
    assert len(r3["delivery_results"]) == 1
    assert r3["delivery_results"][0]["trigger_kind"] == "overdue_once"
    assert r3["delivery_results"][0]["trigger_event_ids"] == ["eB"]


def test_f10_failed_delivery_respects_backoff_and_reuses_identity(tmp_path: Path):
    """F10: Failed delivery waits for retry_backoff_ms and reuses exact delivery_id & card_id with CAS."""
    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_f10", symbol="US.AAPL", strike=100.0)]
    t0 = 1_797_900_000_000
    backoff_ms = 60_000
    calls: list[dict[str, Any]] = []

    def fail_then_succeed(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"outcome": "failed", "error": "net_down"}
        return {"outcome": "sent", "message_id": "m_retry_ok"}

    # 1) Initial attempt fails -> scheduled for t0 + 60_000
    r1 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=fail_then_succeed, patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0, retry_backoff_ms=backoff_ms,
    )
    assert r1["delivery_results"][0]["outcome"] == "failed"
    dlv_id = r1["delivery_results"][0]["delivery_id"]
    card_id = r1["delivery_results"][0]["card_id"]
    assert len(calls) == 1

    # 2) 1ms later -> MUST respect backoff (zero sends, status=retry_backoff_pending)!
    r2 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=fail_then_succeed, patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + 1, retry_backoff_ms=backoff_ms,
    )
    assert len(calls) == 1
    assert r2["delivery_results"][0]["status"] == "retry_backoff_pending"
    assert r2["delivery_results"][0]["delivery_id"] == dlv_id

    # 3) After backoff expires -> retries with EXACT SAME delivery_id & card_id!
    r3 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=fail_then_succeed, patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + backoff_ms, retry_backoff_ms=backoff_ms,
    )
    assert len(calls) == 2
    assert r3["delivery_results"][0]["outcome"] == "sent"
    assert r3["delivery_results"][0]["delivery_id"] == dlv_id
    assert r3["delivery_results"][0]["card_id"] == card_id


def test_f11_empty_or_none_patch_receipt_stays_patch_unknown(tmp_path: Path):
    """F11: Missing/empty/None PATCH receipt is NEVER treated as 'sent'/'completed'."""
    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_f11", symbol="US.AAPL", strike=100.0)]
    t0 = 1_797_900_000_000

    r1 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=lambda **_: {"outcome": "sent", "message_id": "m_f11"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0,
    )
    card_id = r1["delivery_results"][0]["card_id"]
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        rec = read_assignment_state(conn, "lx")["records"]["e_f11"]
    execute_card_action(
        card_id=card_id,
        card_version=1,
        action="confirm",
        event_ids=["e_f11"],
        expected_versions={"e_f11": rec["state_version"]},
        expected_evidence_fingerprints={"e_f11": rec["evidence_fingerprint"]},
        actor="ou_admin",
        operation_id="op-f11",
        runtime_root=tmp_path,
        now_ms=t0 + 1000,
    )

    # Empty dict or None from patch_fn -> MUST stay patch_unknown (NOT completed!)
    for bad_receipt in (None, {}):
        sweep = sweep_pending_card_patches(
            account="lx",
            patch_fn=lambda **_: bad_receipt,
            runtime_root=tmp_path,
            now_ms=t0 + 10_000_000,
            retry_backoff_ms=0,
        )
        assert len(sweep) == 1
        assert sweep[0]["outcome"] == "unknown"
        assert sweep[0]["card_state"] == "patch_unknown"

    # Explicit success (code=0) completes it!
    sweep_ok = sweep_pending_card_patches(
        account="lx",
        patch_fn=lambda **_: {"code": 0},
        runtime_root=tmp_path,
        now_ms=t0 + 20_000_000,
        retry_backoff_ms=0,
    )
    assert sweep_ok[0]["outcome"] == "sent"
    assert sweep_ok[0]["card_state"] == "completed"


def test_f12_cli_sell_put_cash_separates_broker_and_market(tmp_path: Path):
    """F12: CLI sell-put-cash keeps --broker and --market separate so --broker us and conflicts fail closed."""
    import argparse
    from src.application.agent_tool_contracts import AgentToolError
    from src.interfaces.cli.scheduler_ops import add_scheduler_commands, handle_scheduler_command

    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(
        json.dumps(
            {
                "_resolved": {"market": "us"},
                "portfolio": {"source": "futu", "base_currency": "CNY"},
                "account_settings": {
                    "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}},
                },
            }
        ),
        encoding="utf-8",
    )

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    add_scheduler_commands(sub)

    # 1) --broker us MUST be rejected (market token not allowed for --broker)!
    args_broker_us = parser.parse_args(
        ["sell-put-cash", "--config", str(cfg_path), "--account", "lx", "--broker", "us", "--no-exchange-rates"]
    )
    assert args_broker_us.broker == "us"
    assert args_broker_us.market is None
    with pytest.raises((ValueError, AgentToolError), match="market code"):
        handle_scheduler_command(args_broker_us, repo_base_fn=lambda: tmp_path)

    # 2) --broker 长桥 --market hk MUST be rejected (in BOTH flag orders)!
    for argv in (
        ["sell-put-cash", "--config", str(cfg_path), "--account", "lx", "--broker", "长桥", "--market", "hk", "--no-exchange-rates"],
        ["sell-put-cash", "--config", str(cfg_path), "--account", "lx", "--market", "hk", "--broker", "长桥", "--no-exchange-rates"],
    ):
        args_conflict = parser.parse_args(argv)
        with pytest.raises(AgentToolError, match="account_broker_conflict"):
            handle_scheduler_command(args_conflict, repo_base_fn=lambda: tmp_path)


# ---------------------------------------------------------------------------
# Regression Suite for Code Review R2 Findings (R2-01 through R2-14)
# ---------------------------------------------------------------------------


def test_r2_01_readonly_uninitialized_projection_consistent_in_sell_put_and_brief(tmp_path: Path):
    """R2-01: Uninitialized no-DB read-only projection preserves remaining USD 10,000 across sell-put & brief."""
    import pandas as pd
    from src.application.assignment_cash_reserve_bridge import attach_futu_assignment_cash_reserve
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.sell_put_cash import enrich_sell_put_candidates_with_cash

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r201", strike=100.0, contracts=1,
    )
    snap = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)
    option_ctx = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": snap["ledger_watermark"]["decision_state_fingerprint"],
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
        "as_of_utc": "2026-12-28T00:00:00+00:00",
    }
    raw_portfolio = cash_portfolio(
        {
            "cash_by_currency": {"USD": 20_000.0},
            "cash_gross_by_currency": {"USD": 20_000.0},
            "source_observed_at": "2026-12-28T00:00:00+00:00",
            "option_ctx": option_ctx,
        },
        account="lx",
        account_id="1001",
    )
    raw_portfolio.pop("assignment_cash_reserve", None)
    attached = attach_futu_assignment_cash_reserve(
        context=raw_portfolio,
        account="lx",
        data_config=data_cfg,
        base=tmp_path,
        runtime_root=tmp_path,
        persist=False,
    )
    assert not assignment_db_path(tmp_path).exists()
    assert attached["assignment_cash_reserve"]["reserved_by_currency"] == {"USD": 10_000.0}

    conv = _converter()
    # 1) Scalar sell-put -> USD 10,000 remaining -> 1 contract (NOT cash_position_snapshot_mismatch!)
    scalar = sell_put_opening_capacity(
        symbol="US.AAPL",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=attached,
        exchange_rate_converter=conv,
        runtime_root=tmp_path,
    )
    assert scalar["put_cash_capacity_available"] is True
    assert scalar["put_cash_free"] == 10_000.0
    assert scalar["max_new_contracts"] == 1

    # 2) Batch sell-put -> matches scalar (USD 10,000 free, 1 contract)
    df = pd.DataFrame([{"symbol": "US.AAPL", "strike": 100.0, "multiplier": 100, "currency": "USD"}])
    batch = enrich_sell_put_candidates_with_cash(
        df_labeled=df,
        symbol="US.AAPL",
        portfolio_ctx=attached,
        exchange_rate_converter=conv,
        runtime_root=tmp_path,
    )
    assert float(batch["cash_free_effective_native"].iloc[0]) == 10_000.0
    assert int(batch["max_new_contracts"].iloc[0]) == 1

    # 3) Daily decision brief -> matches (USD 10,000 free, NOT mismatch!)
    funds, reliable = _build_funds(
        portfolio_context=attached,
        option_positions_context=option_ctx,
        data_gaps=[],
        runtime_root=tmp_path,
    )
    assert reliable is True
    assert funds["cash_occupancy_by_currency"]["USD"]["conservative_available"] == 10_000.0
    assert not assignment_db_path(tmp_path).exists()


def test_r2_02_wheel_scan_rejects_stale_summary_after_undo_and_ledger_drift(tmp_path: Path):
    """R2-02: Wheel build_shared_cash_capacity_fact rejects stale frozen summary after undo or ledger drift."""
    from src.application.ledger.wheel_capacity import build_shared_cash_capacity_fact

    db_path, _data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r202", strike=2.20, contracts=1, multiplier=100,
    )
    snap = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)
    binding = "futu:REAL:1001"
    now_ms = 1_797_900_000_000
    observe_assignment_cash_reserves(
        account="lx",
        binding=binding,
        trade_events=snap["trade_events"],
        ledger_watermark=snap["ledger_watermark"],
        runtime_root=tmp_path,
        persist=True,
        now_ms=now_ms,
    )
    # Confirm e_r202 -> USD 0 reserved
    prev = create_action_preview(
        account="lx",
        binding=binding,
        action="confirm",
        event_ids=["e_r202"],
        channel="feishu",
        sender_id="ou_admin",
        conversation_id="c1",
        runtime_root=tmp_path,
        now_ms=now_ms + 1000,
    )
    confirmed_res = execute_action_preview(
        preview_id=prev["preview_id"],
        actor="ou_admin",
        channel="feishu",
        sender_id="ou_admin",
        conversation_id="c1",
        operation_id="op-r202-confirm",
        runtime_root=tmp_path,
        now_ms=now_ms + 1100,
    )
    frozen_summary = confirmed_res["summary"]
    assert frozen_summary["reserved_by_currency"] == {}

    option_ctx = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": snap["ledger_watermark"]["decision_state_fingerprint"],
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
    }
    portfolio_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 220.0},
            "cash_gross_by_currency": {"USD": 220.0},
            "assignment_cash_reserve": frozen_summary,
            "reserve_runtime_root": str(tmp_path),
        },
        account="lx",
        account_id="1001",
    )
    fx = {"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}}

    # Before undo -> available
    fact_ok = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=portfolio_ctx,
        option_context=option_ctx,
        wheel_read_model={"wheel_branches": []},
        fx_snapshot=fx,
        runtime_root=tmp_path,
    )
    assert fact_ok["status"] == "available"

    # Now undo e_r202 -> USD 220 reserved again; stale frozen portfolio_ctx MUST fail closed!
    undo_prev = create_action_preview(
        account="lx",
        binding=binding,
        action="undo",
        event_ids=["e_r202"],
        channel="feishu",
        sender_id="ou_admin",
        conversation_id="c1",
        runtime_root=tmp_path,
        now_ms=now_ms + 2000,
    )
    execute_action_preview(
        preview_id=undo_prev["preview_id"],
        actor="ou_admin",
        channel="feishu",
        sender_id="ou_admin",
        conversation_id="c1",
        operation_id="op-r202-undo",
        runtime_root=tmp_path,
        now_ms=now_ms + 2100,
    )
    fact_stale = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=portfolio_ctx,
        option_context=option_ctx,
        wheel_read_model={"wheel_branches": []},
        fx_snapshot=fx,
        runtime_root=tmp_path,
    )
    assert fact_stale["status"] == "unavailable"
    assert fact_stale["reason"] == "cash_position_snapshot_mismatch"

    # Different ledger fingerprint -> also rejected!
    option_drifted = {**option_ctx, "decision_state_fingerprint": "different-fp"}
    fact_fp = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=portfolio_ctx,
        option_context=option_drifted,
        wheel_read_model={"wheel_branches": []},
        fx_snapshot=fx,
        runtime_root=tmp_path,
    )
    assert fact_fp["status"] == "unavailable"
    assert fact_fp["reason"] == "cash_position_snapshot_mismatch"


def test_r2_03_daily_brief_enforces_caller_runtime_root_over_frozen_root(tmp_path: Path):
    """R2-03: Daily brief uses caller runtime_root first and rejects frozen context from a different root."""
    from src.application.daily_decision_brief_service import _build_funds

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()
    binding = "futu:REAL:1001"
    now_ms = 1_797_900_000_000

    # Root A has confirmed (0 reserved); Root B has pending (10,000 reserved)
    ev = _assignment_event(event_id="e_r203", strike=100.0, contracts=1, event_time_ms=now_ms)
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev], runtime_root=root_a, persist=True, now_ms=now_ms,
    )
    prev_a = create_action_preview(
        account="lx", binding=binding, action="confirm", event_ids=["e_r203"],
        channel="feishu", sender_id="ou_admin", conversation_id="c1", runtime_root=root_a, now_ms=now_ms + 100,
    )
    summary_a = execute_action_preview(
        preview_id=prev_a["preview_id"], actor="ou_admin", channel="feishu",
        sender_id="ou_admin", conversation_id="c1", operation_id="op-r203-a", runtime_root=root_a, now_ms=now_ms + 200,
    )["summary"]
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev], runtime_root=root_b, persist=True, now_ms=now_ms,
    )

    frozen_from_a = cash_portfolio(
        {
            "cash_by_currency": {"USD": 20_000.0},
            "cash_gross_by_currency": {"USD": 20_000.0},
            "assignment_cash_reserve": summary_a,
            "reserve_runtime_root": str(root_a),
        },
        account="lx",
        account_id="1001",
    )
    option_ctx = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
        "as_of_utc": "2026-12-28T00:00:00+00:00",
    }
    # Matching caller runtime_root=root_a succeeds!
    funds_ok, reliable_ok = _build_funds(
        portfolio_context=frozen_from_a,
        option_positions_context=option_ctx,
        data_gaps=[],
        runtime_root=root_a,
    )
    assert reliable_ok is True
    assert funds_ok["option_opening_reliable"] is True
    assert funds_ok["option_opening_available_by_currency"] == {"USD": 20_000.0}

    # Passing caller runtime_root=root_b MUST reject frozen_from_a!
    funds_bad, _reliable_bad = _build_funds(
        portfolio_context=frozen_from_a,
        option_positions_context=option_ctx,
        data_gaps=[],
        runtime_root=root_b,
    )
    assert funds_bad["option_opening_reliable"] is False
    assert funds_bad["available"] is False
    assert funds_bad["reason"] == "cash_position_snapshot_mismatch"
    assert funds_bad["option_opening_available_by_currency"] == {}
    assert funds_bad["option_opening_available_cny"] is None
    assert funds_bad["cash_occupancy_scope_status"] == "unavailable"


def test_r2_04_same_account_longbridge_assignment_excluded_from_futu_reserve():
    """R2-04: Explicit non-Futu broker assignments on same logical account are excluded; US/HK Futu both kept."""
    ev_futu_us = {
        **_assignment_event(event_id="e_futu_us", symbol="US.AAPL", currency="USD", strike=100.0, contracts=1),
        "broker": "富途",
    }
    ev_futu_hk = {
        **_assignment_event(event_id="e_futu_hk", symbol="HK.00700", currency="HKD", strike=300.0, contracts=1, multiplier=100),
        "broker": "futu",
    }
    ev_lb_us = {
        **_assignment_event(event_id="e_lb_us", symbol="US.NVDA", currency="USD", strike=100.0, contracts=1),
        "broker": "长桥",
    }
    facts = extract_short_put_assignment_facts(
        [ev_futu_us, ev_futu_hk, ev_lb_us],
        account="lx",
        binding="futu:REAL:1001",
    )
    assert sorted(facts.keys()) == ["e_futu_hk", "e_futu_us"]
    summary = assignment_reserve_summary(
        reconcile_assignment_reserves(
            None,
            facts,
            account="lx",
            binding="futu:REAL:1001",
            now_ms=1_797_900_000_000,
            persist=False,
        )
    )
    assert summary["reserved_by_currency"] == {"HKD": 30_000.0, "USD": 10_000.0}


def test_r2_05_assignment_scenario_attaches_bucket3_for_healthy_futu_account(tmp_path: Path, monkeypatch):
    """R2-05: query_portfolio_assignment_scenario attaches Bucket 3 so healthy Futu accounts keep cash coverage."""
    from src.application import portfolio_assignment_scenario as pas
    from src.application.ledger.api import LEDGER_DB_RELATIVE_PATH
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    db_path = (tmp_path / LEDGER_DB_RELATIVE_PATH).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    SQLiteOptionPositionsRepository(db_path)

    cfg_path = tmp_path / "config.us.json"
    cfg = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "base_currency": "CNY"},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    p_ctx = cash_portfolio(
        {"cash_by_currency": {"USD": 20_000.0}, "cash_gross_by_currency": {"USD": 20_000.0}},
        account="lx",
        account_id="1001",
    )
    p_ctx.pop("assignment_cash_reserve", None)

    monkeypatch.setattr(pas, "_load_runtime_and_positions", lambda _accts: ([], str(cfg_path), cfg))
    monkeypatch.setattr(pas, "current_exchange_rate_snapshot", lambda **_k: {"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}})
    monkeypatch.setattr(pas, "project_exchange_rate_snapshot", lambda s, **_k: s)
    monkeypatch.setattr(pas, "load_account_portfolio_context", lambda **_k: deepcopy(p_ctx))
    captured: dict[str, Any] = {}

    def fake_collect(**kwargs):
        captured.update(kwargs)
        return pas.collect_assignment_portfolio_evidence(**kwargs)

    # Verify the loaded context passed to collect_assignment_portfolio_evidence has Bucket 3 attached!
    monkeypatch.setattr(pas, "read_portfolio_valuation_evidence", lambda **_k: {"status": "complete", "holdings": [], "warnings": []})
    orig_collect = pas.collect_assignment_portfolio_evidence
    monkeypatch.setattr(
        pas,
        "collect_assignment_portfolio_evidence",
        lambda **kwargs: (captured.update(kwargs), orig_collect(**kwargs))[1],
    )
    pas.query_portfolio_assignment_scenario(accounts=["lx"], scenario="short_put")
    assert captured["futu_contexts"]["lx"]["assignment_cash_reserve"]["status"] == "available"
    assert captured["futu_contexts"]["lx"]["assignment_cash_reserve"]["reserved_by_currency"] == {}


def test_r2_06_cash_headroom_query_fails_closed_if_ledger_disappears_before_tail_recheck(tmp_path: Path, monkeypatch):
    """R2-06: If ledger DB disappears after initial read before tail recheck, query fails closed."""
    import src.application.cash_headroom_query as q

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r206", strike=100.0, contracts=1,
    )
    cfg = {
        "_resolved": {"market": "us"},
        "account_settings": {"lx": {"futu": {"account_id": "1001", "trd_env": "REAL"}}},
        "portfolio": {"source": "futu", "base_currency": "CNY"},
    }
    base_portfolio = cash_portfolio(
        {"cash_by_currency": {"USD": 20_000.0}, "cash_gross_by_currency": {"USD": 20_000.0}},
        account="lx",
        account_id="1001",
    )
    base_portfolio.pop("assignment_cash_reserve", None)

    monkeypatch.setattr(q, "load_account_portfolio_context", lambda **_: deepcopy(base_portfolio))
    orig_read = q._read_assignment_reserve_snapshot_readonly

    def _read_then_unlink(**kwargs):
        res = orig_read(**kwargs)
        db_path.unlink()
        return res

    monkeypatch.setattr(q, "_read_assignment_reserve_snapshot_readonly", _read_then_unlink)
    out = q.query_sell_put_cash(
        account="lx",
        data_config=data_cfg,
        output_format="json",
        base_dir=tmp_path,
        runtime_config=cfg,
        write_cache=False,
        no_exchange_rates=True,
    )
    assert out["assessment"]["status"] == "unable"
    assert out["cash_free_usd"] is None
    assert "cash_position_snapshot_mismatch" in out["assessment"]["reason_codes"]


def test_r2_07_per_event_evidence_isolation_and_sync_without_feishu_route(tmp_path: Path):
    """R2-07: Broker evidence is isolated per clearing date/currency, and baseline persists even without Feishu route."""
    from src.application.assignment_cash_notification import (
        _build_per_event_broker_evidence,
        dispatch_assignment_cash_notifications_for_account,
    )

    ev1 = _assignment_event(
        event_id="e_d1",
        symbol="US.AAPL",
        strike=100.0,
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "clearing_date": "2026-12-22"},
    )
    ev2 = _assignment_event(
        event_id="e_d2",
        symbol="US.MSFT",
        strike=200.0,
        stock_settlement={"side": "buy", "shares": 100, "price": 200.0, "currency": "USD", "clearing_date": "2026-12-23"},
    )
    facts = extract_short_put_assignment_facts([ev1, ev2], account="lx", binding="futu:REAL:1001")

    class DayGateway:
        def __init__(self, d2_flows: list[dict[str, Any]]):
            self.d2_flows = d2_flows

        def get_cash_flows(self, **kwargs):
            if kwargs["clearing_date"] == "2026-12-22":
                return [{"cashflow_id": "cf_d1", "currency": "USD", "amount": -10000.0}]
            return list(self.d2_flows)

    ev_map_a = _build_per_event_broker_evidence(facts, gateway=DayGateway([]), account_id="1001", environment="REAL")
    ev_map_b = _build_per_event_broker_evidence(
        facts,
        gateway=DayGateway([{"cashflow_id": "cf_d2", "currency": "USD", "amount": -20000.0}]),
        account_id="1001",
        environment="REAL",
    )
    # Changing Dec 23 flows MUST NOT change Dec 22 evidence!
    assert ev_map_a["e_d1"] == ev_map_b["e_d1"]
    assert ev_map_a["e_d2"] != ev_map_b["e_d2"]

    # Without any Feishu route, dispatch still persists baseline (synced_no_route)!
    _db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r207", strike=100.0, contracts=1,
    )
    cfg = {
        "_resolved": {"market": "us"},
        "notifications": {"enabled": True, "provider": "wechat_clawbot", "channel": "wechat", "target": "u1"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL", "host": "offline"}}},
    }
    res = dispatch_assignment_cash_notifications_for_account(
        base=tmp_path,
        config=cfg,
        account="lx",
        runtime_root=tmp_path,
        data_config=data_cfg,
        now_ms=1_797_900_000_000,
    )
    assert res["status"] == "synced_no_route"
    assert res["reserve_summary"]["reserved_by_currency"] == {"USD": 10_000.0}
    assert assignment_db_path(tmp_path).exists()


def test_r2_08_card_callback_rejects_missing_evidence_and_untrusted_ledger(tmp_path: Path, monkeypatch):
    """R2-08: Admin callback without live binding/ledger or with ledger_trusted=False MUST fail closed."""
    from src.application.bot.control.operation_policy import InboundOperationPolicy

    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r208", strike=100.0, contracts=1)]
    run = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=lambda **_: {"outcome": "sent", "message_id": "m_r208"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=1_797_900_000_000,
    )
    card_id = run["delivery_results"][0]["card_id"]
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        rec = read_assignment_state(conn, "lx")["records"]["e_r208"]

    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-r208-hmac-secret-0123456789abcdef")
    admin_policy = InboundOperationPolicy(
        operations_enabled=True,
        trade_write_enabled=True,
        symbol_write_enabled=False,
        upgrade_write_enabled=False,
        model_write_enabled=False,
        monitor_run_enabled=False,
        admin_senders=("feishu:ou_admin",),
    )
    cb_no_acct = {
        "card_id": card_id,
        "card_version": 1,
        "action": "confirm",
        "event_ids": ["e_r208"],
        "expected_versions": {"e_r208": rec["state_version"]},
        "expected_evidence_fingerprints": {"e_r208": rec["evidence_fingerprint"]},
    }

    # 1) Missing config/binding/events -> REJECTED!
    with pytest.raises(ValueError, match="assignment_current_binding_required"):
        handle_assignment_card_callback(
            callback_value=cb_no_acct,
            sender_id="ou_admin",
            allowed_senders="ou_admin",
            operation_id="op-r208-no-cfg",
            operation_policy=admin_policy,
            runtime_root=tmp_path,
        )

    # 2) Binding provided but ledger_trade_events missing -> REJECTED!
    with pytest.raises(ValueError, match="assignment_live_ledger_required"):
        handle_assignment_card_callback(
            callback_value=cb_no_acct,
            sender_id="ou_admin",
            allowed_senders="ou_admin",
            operation_id="op-r208-no-ledger",
            operation_policy=admin_policy,
            expected_binding=binding,
            runtime_root=tmp_path,
        )

    # 3) ledger_trusted=False -> REJECTED even when account omitted!
    with pytest.raises(ValueError, match="assignment_ledger_untrusted"):
        handle_assignment_card_callback(
            callback_value=cb_no_acct,
            sender_id="ou_admin",
            allowed_senders="ou_admin",
            operation_id="op-r208-untrusted",
            operation_policy=admin_policy,
            expected_binding=binding,
            ledger_trade_events=events,
            ledger_trusted=False,
            runtime_root=tmp_path,
        )

    # 4) Mismatched payload account -> REJECTED!
    with pytest.raises(ValueError, match="assignment_card_account_mismatch"):
        handle_assignment_card_callback(
            callback_value={**cb_no_acct, "account": "other_acct"},
            sender_id="ou_admin",
            allowed_senders="ou_admin",
            operation_id="op-r208-wrong-acct",
            operation_policy=admin_policy,
            expected_binding=binding,
            ledger_trade_events=events,
            runtime_root=tmp_path,
        )

    # Reserve MUST remain untouched!
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        st = read_assignment_state(conn, "lx")
    assert st["records"]["e_r208"]["status"] == "pending"


def test_r2_09_feishu_transient_error_classified_as_unknown_not_retried(tmp_path: Path):
    """R2-09: FeishuTransientError on send is classified as 'unknown' and NEVER auto-retried after backoff."""
    from src.infrastructure.feishu_bitable import FeishuTransientError

    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r209", strike=100.0)]
    t0 = 1_797_900_000_000
    calls: list[int] = []

    def transient_send(**_kwargs):
        calls.append(1)
        raise FeishuTransientError("socket timeout")

    r1 = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=transient_send,
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0,
        retry_backoff_ms=60_000,
    )
    assert r1["delivery_results"][0]["outcome"] == "unknown"
    assert len(calls) == 1

    # After backoff elapses, MUST stay frozen (unknown_frozen) with ZERO duplicate send!
    r2 = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=transient_send,
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0 + 60_001,
        retry_backoff_ms=60_000,
    )
    assert r2["delivery_results"][0]["status"] == "unknown_frozen"
    assert len(calls) == 1


def test_r2_10_card_patch_revoked_when_recipient_route_changes(tmp_path: Path):
    """R2-10: Changing route from A to B revokes A's old card instead of PATCHing A's message."""
    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r210", strike=100.0)]
    t0 = 1_797_900_000_000

    r1 = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=lambda **_: {"outcome": "sent", "message_id": "m_route_a"},
        patch_fn=lambda **_: {"outcome": "sent"},
        route_key="route_A",
        runtime_root=tmp_path,
        now_ms=t0,
    )
    card_id = r1["delivery_results"][0]["card_id"]
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        rec = read_assignment_state(conn, "lx")["records"]["e_r210"]
    execute_card_action(
        card_id=card_id,
        card_version=1,
        action="confirm",
        event_ids=["e_r210"],
        expected_versions={"e_r210": rec["state_version"]},
        expected_evidence_fingerprints={"e_r210": rec["evidence_fingerprint"]},
        actor="ou_admin",
        operation_id="op-r210",
        runtime_root=tmp_path,
        now_ms=t0 + 1000,
    )

    patch_calls: list[dict[str, Any]] = []
    r2 = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=lambda **_: {"outcome": "sent", "message_id": "m_unexpected"},
        patch_fn=lambda **kw: patch_calls.append(kw) or {"outcome": "sent"},
        route_key="route_B",
        runtime_root=tmp_path,
        now_ms=t0 + 2000,
    )
    assert patch_calls == []
    assert r2["patch_results"][0]["card_state"] == "route_revoked"
    assert r2["patch_results"][0]["reason"] == "route_not_authorized"


def test_r2_11_interrupted_send_lease_expiry_and_controlled_admin_resolution(tmp_path: Path):
    """R2-11: Crash-orphaned send_started transitions to unknown after lease, and admin resolution unblocks new events."""
    from src.application.assignment_cash_notification import resolve_unknown_delivery

    binding = "futu:REAL:1001"
    ev_a = _assignment_event(event_id="e_r211_a", strike=100.0)
    ev_b = _assignment_event(event_id="e_r211_b", strike=150.0)
    t0 = 1_797_900_000_000

    class SimulatedCrash(BaseException):
        pass

    def crash_on_send(**_kwargs):
        raise SimulatedCrash("process killed before receipt")

    with pytest.raises(SimulatedCrash):
        run_assignment_cash_notifications(
            account="lx",
            binding=binding,
            trade_events=[ev_a],
            send_fn=crash_on_send,
            patch_fn=lambda **_: {"outcome": "sent"},
            runtime_root=tmp_path,
            now_ms=t0,
        )

    # 7 days later with new event ev_b: lease expired -> transitions to 'unknown', still NO blind resend!
    sent_after: list[dict[str, Any]] = []
    r_frozen = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=[ev_a, ev_b],
        send_fn=lambda **kw: sent_after.append(kw) or {"outcome": "sent", "message_id": "m_new"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0 + 7 * 86_400_000,
    )
    assert r_frozen["delivery_results"][0]["status"] == "unknown_frozen"
    assert sent_after == []
    stuck_dlv_id = r_frozen["delivery_results"][0]["delivery_id"]

    # Operator verifies message never arrived and resolves as mark_failed -> unblocks new batch!
    resolved = resolve_unknown_delivery(
        account="lx",
        delivery_id=stuck_dlv_id,
        resolution="mark_failed",
        actor="ou_admin",
        operation_id="op-resolve-r211",
        runtime_root=tmp_path,
        now_ms=t0 + 7 * 86_400_000 + 1000,
    )
    assert resolved["new_status"] == "failed"

    r_unblocked = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=[ev_a, ev_b],
        send_fn=lambda **kw: sent_after.append(kw) or {"outcome": "sent", "message_id": "m_unblocked"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0 + 7 * 86_400_000 + 2000,
    )
    assert len(sent_after) == 1
    assert r_unblocked["delivery_results"][0]["outcome"] == "sent"
    assert set(r_unblocked["delivery_results"][0]["target_event_ids"]) == {"e_r211_a", "e_r211_b"}


def test_r2_12_ws_text_message_reply_context_json_serializable():
    """R2-12: Feishu inbound text request strips callables so upgrade confirmation receipt_target is JSON-serializable."""
    from src.application.inbound.feishu import feishu_payload_to_inbound_request

    payload = {
        "schema": "2.0",
        "header": {"event_id": "evt_1", "event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_id": {"open_id": "ou_admin"}},
            "message": {
                "message_id": "om_msg_1",
                "chat_id": "oc_chat_1",
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": "/confirm upgrade in_1234567890abcdef"}),
            },
        },
    }
    req = feishu_payload_to_inbound_request(
        payload,
        bot_reply_options={
            "bot_reply_enabled": True,
            "patch_fn": lambda **_: {"code": 0},
            "config_key": "us",
        },
    )
    assert "patch_fn" not in req.reply_context
    # Must serialize cleanly without TypeError!
    serialized = json.dumps(req.reply_context)
    assert "bot_reply_enabled" in serialized


def test_r2_13_permission_request_confirm_and_cancel_hints_parseable():
    """R2-13: Structured permission_request confirm/cancel hints for assignment_reserve parse via real parser."""
    from src.application.bot.control.command_parser import parse_bot_control_command
    from src.application.bot.control.permission_request import _cancel_hint, _confirm_hint

    confirm_text = _confirm_hint("assignment_reserve", "in_123456789abcdef0")
    cancel_text = _cancel_hint("assignment_reserve", "in_123456789abcdef0")
    assert confirm_text == "/confirm assignment-reserve in_123456789abcdef0"
    assert cancel_text == "/cancel assignment-reserve in_123456789abcdef0"

    parsed_confirm = parse_bot_control_command(confirm_text)
    parsed_cancel = parse_bot_control_command(cancel_text)
    assert parsed_confirm is not None and parsed_confirm.intent_name == "assignment_reserve_confirm"
    assert parsed_cancel is not None and parsed_cancel.intent_name == "assignment_reserve_cancel"


def test_r2_14_confirm_preserves_preview_on_read_error_and_recovers_committed_confirmed(tmp_path: Path, monkeypatch):
    """R2-14: Live read failure before confirm keeps previewed; crash after DB commit recovers idempotently."""
    from src.application.bot.control.command_parser import parse_bot_control_command
    from src.application.bot.control.contracts import BotInboundRequest
    from src.application.bot.control.inbound_control import execute_explicit_control
    from src.application.bot.control.operation_store import InboundOperationStore

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r214", strike=80.0, contracts=1,
    )
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(
        json.dumps(
            {
                "_generated": {"schema_version": "1.0", "generator": "options-monitor", "source_format": "yaml", "market": "us"},
                "_resolved": {"source_format": "yaml", "market": "us", "runtime_schema": "config-json-v1"},
                "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
                "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
            }
        ),
        encoding="utf-8",
    )
    snap = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)
    observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=snap["trade_events"],
        ledger_watermark=snap["ledger_watermark"],
        runtime_root=tmp_path,
        persist=True,
        now_ms=1_797_900_000_000,
    )

    monkeypatch.setenv("OM_INBOUND_OPERATIONS_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_TRADE_WRITE_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_ADMIN_OPEN_IDS", "feishu:ou_admin")
    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-r214-hmac-secret-0123456789abcdef")

    store = InboundOperationStore(tmp_path / "inbound_audit.sqlite3")

    def _req(text: str) -> BotInboundRequest:
        return BotInboundRequest(
            channel="feishu",
            sender_id="ou_admin",
            conversation_id="chat-r214",
            text=text,
            config_path=str(cfg_path),
            config_key="us",
            reply_context={"runtime_root": str(tmp_path)},
        )

    res_prev = execute_explicit_control(
        parse_bot_control_command("/assignment-reserve lx preview-confirm e_r214"),
        request=_req("/assignment-reserve lx preview-confirm e_r214"),
        command_id="in_r214_op",
        operation_store=store,
    )
    assert res_prev.ok is True

    # 1) Simulate transient config/ledger read error during confirm -> operation MUST stay 'previewed'!
    from src.application.bot.control import assignment_reserve_operations as aro

    orig_live = aro.load_live_assignment_write_context
    monkeypatch.setattr(aro, "load_live_assignment_write_context", lambda **_k: (_ for _ in ()).throw(OSError("transient_io")))
    with pytest.raises(Exception, match="CONFIG_ERROR|transient_io"):
        execute_explicit_control(
            parse_bot_control_command("/confirm assignment-reserve in_r214_op"),
            request=_req("/confirm assignment-reserve in_r214_op"),
            command_id="in_r214_try1",
            operation_store=store,
        )
    assert store.get("in_r214_op")["status"] == "previewed"
    monkeypatch.setattr(aro, "load_live_assignment_write_context", orig_live)

    # 2) Simulate crash right after business commit before store.mark_applied!
    orig_mark_applied = store.mark_applied
    monkeypatch.setattr(store, "mark_applied", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("crash_before_mark_applied")))
    with pytest.raises(RuntimeError, match="crash_before_mark_applied"):
        execute_explicit_control(
            parse_bot_control_command("/confirm assignment-reserve in_r214_op"),
            request=_req("/confirm assignment-reserve in_r214_op"),
            command_id="in_r214_try2",
            operation_store=store,
        )
    assert store.get("in_r214_op")["status"] == "confirmed"
    monkeypatch.setattr(store, "mark_applied", orig_mark_applied)

    # 3) Retry with SAME operation_id -> reconciles from reserve DB idempotently without re-executing!
    res_rec = execute_explicit_control(
        parse_bot_control_command("/confirm assignment-reserve in_r214_op"),
        request=_req("/confirm assignment-reserve in_r214_op"),
        command_id="in_r214_try3",
        operation_store=store,
    )
    assert res_rec.ok is True
    assert res_rec.result["data"]["status"] == "applied"
    assert res_rec.result["data"]["recovered_from_confirmed"] is True
    assert store.get("in_r214_op")["status"] == "applied"


# ---------------------------------------------------------------------------
# Regression Suite for Code Review R3 Findings (R3-01 .. R3-13)
# ---------------------------------------------------------------------------


def test_r3_01_futu_broker_aliases_preserved_and_non_futu_excluded():
    """R3-01: Canonical normalize_broker preserves Futu aliases (富途牛牛, Futu Securities (Hong Kong), etc.)."""
    from src.application.ledger.event_codec import trade_event_application_payload

    for idx, broker_alias in enumerate(("富途牛牛", "Futu Securities (Hong Kong)", "moomoo", "futu", "us", "hk")):
        ev = {
            **_assignment_event(event_id=f"e_alias_{idx}", strike=100.0, contracts=1),
            "broker": broker_alias,
        }
        decoded = trade_event_application_payload(ev)
        summary = assignment_reserve_summary(
            reconcile_assignment_reserves(
                None,
                extract_short_put_assignment_facts([decoded], account="lx", binding="futu:REAL:1001"),
                account="lx",
                binding="futu:REAL:1001",
                now_ms=1_797_900_000_000,
                persist=False,
            )
        )
        assert summary["reserved_by_currency"] == {"USD": 10_000.0}, f"failed for alias={broker_alias}"

    for idx, ext_broker in enumerate(("长桥", "Longbridge", "IBKR")):
        ev = {
            **_assignment_event(event_id=f"e_ext_{idx}", strike=100.0, contracts=1),
            "broker": ext_broker,
        }
        decoded = trade_event_application_payload(ev)
        summary = assignment_reserve_summary(
            reconcile_assignment_reserves(
                None,
                extract_short_put_assignment_facts([decoded], account="lx", binding="futu:REAL:1001"),
                account="lx",
                binding="futu:REAL:1001",
                now_ms=1_797_900_000_000,
                persist=False,
            )
        )
        assert summary["reserved_by_currency"] == {}, f"external broker leaked: {ext_broker}"


def test_r3_02_option_leg_physical_account_filtering_and_leg_conflict_isolation():
    """R3-02: Foreign option-leg futu_account_id is excluded even without stock_settlement; leg mismatch triggers conflict."""
    # 1) Option leg explicitly belongs to another physical account 9999 with NO stock_settlement -> excluded!
    ev_other_opt = _assignment_event(event_id="e_other_9999", strike=100.0, contracts=1)
    ev_other_opt["raw_payload"]["futu_account_id"] = "9999"
    ev_other_opt["raw_payload"].pop("stock_settlement", None)

    # 2) Option leg 1001 vs stock_settlement 9999 -> isolated conflict on USD!
    ev_conflict = _assignment_event(
        event_id="e_leg_conflict",
        strike=100.0,
        contracts=1,
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "futu_account_id": "9999"},
    )
    ev_conflict["raw_payload"]["futu_account_id"] = "1001"

    # 3) Missing both stock_settlement and option-leg futu_account_id -> kept for current account!
    ev_missing_details = _assignment_event(event_id="e_no_details", strike=50.0, contracts=1)
    ev_missing_details["raw_payload"].pop("stock_settlement", None)

    facts_other = extract_short_put_assignment_facts([ev_other_opt], account="lx", binding="futu:REAL:1001")
    assert facts_other == {}

    facts_missing = extract_short_put_assignment_facts([ev_missing_details], account="lx", binding="futu:REAL:1001")
    assert list(facts_missing.keys()) == ["e_no_details"]

    facts_conflict = extract_short_put_assignment_facts([ev_conflict], account="lx", binding="futu:REAL:1001")
    state_conflict = reconcile_assignment_reserves(
        None, facts_conflict, account="lx", binding="futu:REAL:1001", now_ms=1_797_900_000_000, persist=False,
    )
    summary_conflict = assignment_reserve_summary(state_conflict)
    assert "e_leg_conflict" in summary_conflict["conflict_event_ids"]
    assert "USD" in summary_conflict["blocked_currencies"]


def test_r3_03_default_readonly_evidence_gateway_passes_strict_signature_and_surfaces_errors(
    tmp_path: Path, monkeypatch
):
    """R3-03: Default readonly evidence gateway passes exact required kwargs to build_ready_futu_broker_gateway."""
    import inspect
    from src.adapters.futu import portfolio_context as fpc
    from src.application.assignment_cash_notification import (
        dispatch_assignment_cash_notifications_for_account,
    )

    real_sig = inspect.signature(fpc.build_ready_futu_broker_gateway)
    calls: list[dict[str, Any]] = []
    cashflow_calls: list[dict[str, Any]] = []
    closed: list[bool] = []

    class FakeGW:
        def get_cash_flows(self, **kwargs):
            cashflow_calls.append(dict(kwargs))
            return [{"cashflow_id": "cf1", "currency": "USD", "amount": -10000.0}]

        def close(self):
            closed.append(True)

    def strict_builder(*args, **kwargs):
        bound = real_sig.bind(*args, **kwargs)
        calls.append(dict(bound.arguments))
        return FakeGW()

    from src.adapters.futu import broker_futu
    monkeypatch.setattr(broker_futu, "build_ready_broker_gateway", strict_builder)
    _db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r303", strike=100.0, contracts=1,
    )
    cfg = {
        "_resolved": {"market": "us"},
        "notifications": {"enabled": True, "routes": []},
        "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL", "host": "127.0.0.1", "port": 11111}}
        },
    }
    res_ok = dispatch_assignment_cash_notifications_for_account(
        base=tmp_path, config=cfg, account="lx", runtime_root=tmp_path, data_config=data_cfg, now_ms=1_797_900_000_000,
    )
    assert res_ok["evidence_fetch_status"] == "ok"
    assert len(calls) == 1
    assert set(calls[0]["expected_account_ids"]) == {"1001"}
    assert calls[0]["trd_env"] == "REAL"
    assert calls[0]["is_option_chain_cache_enabled"] is False
    assert len(cashflow_calls) == 1
    assert closed == [True]

    # Gateway failure MUST surface visibly in evidence_fetch_status/error instead of silently becoming None!
    monkeypatch.setattr(
        broker_futu,
        "build_ready_broker_gateway",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("opend_unreachable")),
    )
    res_err = dispatch_assignment_cash_notifications_for_account(
        base=tmp_path, config=cfg, account="lx", runtime_root=tmp_path, data_config=data_cfg, now_ms=1_797_905_000_000,
    )
    assert res_err["evidence_fetch_status"] == "error"
    assert "opend_unreachable" in str(res_err.get("evidence_fetch_error") or "")


def test_r3_04_card_callback_enforces_route_authorization_and_never_patches_revoked_recipient(
    tmp_path: Path, monkeypatch
):
    """R3-04: Immediate card callback never PATCHes revoked routes or unverified routes."""
    from src.application.bot.control.operation_policy import InboundOperationPolicy

    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r304", strike=100.0, contracts=1)]
    t0 = 1_797_900_000_000

    # Send card A on route_A, then revoke route_A and send card B on route_B (triggered by evidence change)
    r_a = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=lambda **_: {"outcome": "sent", "message_id": "m_A"},
        patch_fn=lambda **_: {"outcome": "sent"},
        route_key="route_A",
        runtime_root=tmp_path,
        now_ms=t0,
    )
    card_a = r_a["delivery_results"][0]["card_id"]
    # Evidence changes -> new card B on route_B (while route_A was still active at send time, then revoked before callback!)
    r_b = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        broker_evidence_by_event_id={"e_r304": {"broker_cash_flow_summary": {"status": "matched", "count": 1}}},
        send_fn=lambda **_: {"outcome": "sent", "message_id": "m_B"},
        patch_fn=lambda **_: {"outcome": "sent"},
        route_key="route_B",
        allowed_route_keys=["route_A", "route_B"],
        runtime_root=tmp_path,
        now_ms=t0 + 1000,
    )
    card_b = r_b["delivery_results"][0]["card_id"]
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        rec = read_assignment_state(conn, "lx")["records"]["e_r304"]

    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-r304-hmac-key-0123456789abcdef")
    admin_policy = InboundOperationPolicy(
        operations_enabled=True,
        trade_write_enabled=True,
        symbol_write_enabled=False,
        upgrade_write_enabled=False,
        model_write_enabled=False,
        monitor_run_enabled=False,
        admin_senders=("feishu:ou_admin",),
    )

    # Confirm on card B with ONLY route_B authorized -> m_B is PATCHed, m_A is NEVER PATCHed and becomes route_revoked!
    patched_msgs: list[str] = []
    res = handle_assignment_card_callback(
        callback_value={
            "card_id": card_b,
            "card_version": 1,
            "action": "confirm",
            "event_ids": ["e_r304"],
            "expected_versions": {"e_r304": rec["state_version"]},
            "expected_evidence_fingerprints": {"e_r304": rec["evidence_fingerprint"]},
        },
        sender_id="ou_admin",
        allowed_senders="ou_admin",
        operation_id="op-r304-confirm",
        operation_policy=admin_policy,
        expected_binding=binding,
        ledger_trade_events=events,
        allowed_route_keys=["route_B"],
        patch_fn=lambda **kw: patched_msgs.append(kw["message_id"]) or {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0 + 2000,
    )
    assert patched_msgs == ["m_B"]
    assert any(p["card_id"] == card_a and p["card_state"] == "route_revoked" for p in res["patch_results"])

    # Undo -> card_a MUST remain route_revoked and NOT be re-queued into queued_patch_card_ids!
    prev_undo = create_action_preview(
        account="lx", binding=binding, action="undo", event_ids=["e_r304"],
        channel="feishu", sender_id="ou_admin", conversation_id="c1", runtime_root=tmp_path, now_ms=t0 + 3000,
    )
    undone = execute_action_preview(
        preview_id=prev_undo["preview_id"], actor="ou_admin", channel="feishu",
        sender_id="ou_admin", conversation_id="c1", operation_id="op-r304-undo",
        runtime_root=tmp_path, now_ms=t0 + 3100,
    )
    assert card_a not in undone["queued_patch_card_ids"]

    # Confirm with notifications disabled config -> NEVER calls patch_fn!
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        rec3 = read_assignment_state(conn, "lx")["records"]["e_r304"]
        v_b = conn.execute("SELECT card_version FROM assignment_notification_cards WHERE card_id = ?", (card_b,)).fetchone()[0]
    patched_disabled: list[str] = []
    handle_assignment_card_callback(
        callback_value={
            "card_id": card_b,
            "card_version": v_b,
            "action": "confirm",
            "event_ids": ["e_r304"],
            "expected_versions": {"e_r304": rec3["state_version"]},
            "expected_evidence_fingerprints": {"e_r304": rec3["evidence_fingerprint"]},
        },
        sender_id="ou_admin",
        allowed_senders="ou_admin",
        operation_id="op-r304-disabled",
        operation_policy=admin_policy,
        config={"notifications": {"enabled": False}},
        expected_binding=binding,
        ledger_trade_events=events,
        patch_fn=lambda **kw: patched_disabled.append(kw["message_id"]) or {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0 + 4000,
    )
    assert patched_disabled == []


def test_r3_05_resolve_delivery_requires_message_id_and_queues_patch_on_concurrent_confirm(tmp_path: Path):
    """R3-05: confirm_sent requires message_id and compares against immutable sent_rendered_fingerprint."""
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.assignment_cash_notification import (
        resolve_unknown_delivery,
        sweep_pending_card_patches,
    )
    from src.application.bot.control.command_parser import parse_bot_control_command

    # 1) Parser rejects confirm-sent without message_id!
    with pytest.raises(AgentToolError, match="message_id"):
        parse_bot_control_command("/assignment-reserve lx preview-resolve-delivery dlv_1 confirm-sent", accounts=["lx"])

    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r305", strike=100.0)]
    t0 = 1_797_900_000_000
    r1 = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=lambda **_: {"outcome": "unknown"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0,
    )
    dlv_id = r1["delivery_results"][0]["delivery_id"]
    card_id = r1["delivery_results"][0]["card_id"]

    # 2) Direct resolve_unknown_delivery(confirm_sent) without provider_message_id MUST fail!
    with pytest.raises(ValueError, match="confirm_sent_requires_provider_message_id"):
        resolve_unknown_delivery(
            account="lx",
            delivery_id=dlv_id,
            resolution="confirm_sent",
            actor="ou_admin",
            operation_id="op-r305-noid",
            provider_message_id=None,
            runtime_root=tmp_path,
            now_ms=t0 + 100,
        )

    # 3) Confirm the last pending record BEFORE resolving unknown delivery with late message_id!
    prev = create_action_preview(
        account="lx", binding=binding, action="confirm", event_ids=["e_r305"],
        channel="feishu", sender_id="ou_admin", conversation_id="c1", runtime_root=tmp_path, now_ms=t0 + 200,
    )
    execute_action_preview(
        preview_id=prev["preview_id"], actor="ou_admin", channel="feishu",
        sender_id="ou_admin", conversation_id="c1", operation_id="op-r305-confirm",
        runtime_root=tmp_path, now_ms=t0 + 300,
    )

    resolved = resolve_unknown_delivery(
        account="lx",
        delivery_id=dlv_id,
        resolution="confirm_sent",
        actor="ou_admin",
        operation_id="op-r305-sent",
        provider_message_id="m_old_card",
        runtime_root=tmp_path,
        now_ms=t0 + 400,
    )
    # Card MUST be queued as patch_pending (NOT falsely completed)!
    assert resolved["card_state"] == "patch_pending"

    patched: list[str] = []
    sweep = sweep_pending_card_patches(
        account="lx",
        patch_fn=lambda **kw: patched.append(kw["message_id"]) or {"outcome": "sent"},
        allowed_route_keys=["default"],
        runtime_root=tmp_path,
        now_ms=t0 + 500,
    )
    assert patched == ["m_old_card"]
    assert sweep[0]["card_state"] == "completed"
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        assert conn.execute(
            "SELECT card_state FROM assignment_notification_cards WHERE card_id = ?", (card_id,)
        ).fetchone()[0] == "completed"


def test_r3_06_delivery_claim_token_blocks_in_flight_resolution_stale_receipt_and_stale_preview(tmp_path: Path):
    """R3-06: Active lease blocks resolve; late send receipt cannot overwrite resolution; stale attempt preview rejected."""
    from src.application.assignment_cash_notification import resolve_unknown_delivery

    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r306", strike=100.0)]
    t0 = 1_797_900_000_000
    lease_ms = 60_000

    # 1) During in-flight send: within lease -> rejected; after lease -> admin confirms sent; late failure MUST NOT overwrite!
    def send_with_late_failure(**_kwargs):
        with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
            dlv = conn.execute("SELECT delivery_id, attempt_count, claim_token FROM assignment_notification_deliveries").fetchone()
        # Within active lease -> REJECTED!
        with pytest.raises(ValueError, match="assignment_delivery_send_in_progress"):
            resolve_unknown_delivery(
                account="lx",
                delivery_id=dlv["delivery_id"],
                resolution="confirm_sent",
                actor="ou_admin",
                operation_id="op-r306-early",
                provider_message_id="m_1",
                send_lease_ms=lease_ms,
                runtime_root=tmp_path,
                now_ms=t0 + 10_000,
            )
        # After lease expires -> admin resolves confirm_sent!
        resolve_unknown_delivery(
            account="lx",
            delivery_id=dlv["delivery_id"],
            resolution="confirm_sent",
            actor="ou_admin",
            operation_id="op-r306-after-lease",
            provider_message_id="m_1",
            expected_attempt_count=dlv["attempt_count"],
            expected_claim_token=dlv["claim_token"],
            send_lease_ms=lease_ms,
            runtime_root=tmp_path,
            now_ms=t0 + lease_ms + 1,
        )
        return {"outcome": "failed", "error": "late_timeout_after_admin_confirm"}

    r_late = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=send_with_late_failure,
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0,
        send_lease_ms=lease_ms,
    )
    assert r_late["delivery_results"][0]["status"] == "receipt_superseded_stale"
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        row = conn.execute("SELECT status, provider_message_id FROM assignment_notification_deliveries").fetchone()
    assert row["status"] == "sent"
    assert row["provider_message_id"] == "m_1"

    # 2) Dual-admin stale preview: attempt 1 unknown -> mark_failed -> attempt 2 unknown -> attempt 1 params rejected!
    root2 = tmp_path / "dual"
    root2.mkdir()
    r_att1 = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=lambda **_: {"outcome": "unknown"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root2,
        now_ms=t0,
    )
    dlv2 = r_att1["delivery_results"][0]["delivery_id"]
    with assignment_tx(assignment_db_path(root2), persist=False) as conn:
        att1_row = conn.execute(
            "SELECT attempt_count, claim_token FROM assignment_notification_deliveries WHERE delivery_id = ?",
            (dlv2,),
        ).fetchone()
    # Admin B marks attempt 1 failed
    resolve_unknown_delivery(
        account="lx",
        delivery_id=dlv2,
        resolution="mark_failed",
        actor="ou_admin_b",
        operation_id="op-r306-b-fail",
        expected_attempt_count=att1_row["attempt_count"],
        expected_claim_token=att1_row["claim_token"],
        runtime_root=root2,
        now_ms=t0 + 1000,
    )
    # Retry creates attempt 2 (also unknown, new claim_token)
    run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=lambda **_: {"outcome": "unknown"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root2,
        now_ms=t0 + 2000,
    )
    # Admin A tries to resolve using stale attempt 1 parameters -> REJECTED!
    with pytest.raises(ValueError, match="assignment_delivery_claim_stale"):
        resolve_unknown_delivery(
            account="lx",
            delivery_id=dlv2,
            resolution="confirm_sent",
            actor="ou_admin_a",
            operation_id="op-r306-a-stale",
            provider_message_id="m_stale",
            expected_attempt_count=att1_row["attempt_count"],
            expected_claim_token=att1_row["claim_token"],
            runtime_root=root2,
            now_ms=t0 + 3000,
        )


def test_r3_07_08_09_stale_reconcile_concurrent_retry_and_unwrapped_recovery_receipt(
    tmp_path: Path, monkeypatch
):
    """R3-07/08/09: Stale cleanup exempts assignment_reserve; active confirm returns in_progress; recovery returns unwrapped receipt."""
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.bot.control.command_parser import parse_bot_control_command
    from src.application.bot.control.contracts import BotInboundRequest
    from src.application.bot.control.inbound_control import execute_explicit_control
    from src.application.bot.control.operation_store import InboundOperationStore

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r307", strike=100.0, contracts=1,
    )
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(
        json.dumps(
            {
                "_generated": {"schema_version": "1.0", "generator": "options-monitor", "source_format": "yaml", "market": "us"},
                "_resolved": {"source_format": "yaml", "market": "us", "runtime_schema": "config-json-v1"},
                "accounts": ["lx"],
                "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
                "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
            }
        ),
        encoding="utf-8",
    )
    snap = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)
    observe_assignment_cash_reserves(
        account="lx",
        binding="futu:REAL:1001",
        trade_events=snap["trade_events"],
        ledger_watermark=snap["ledger_watermark"],
        runtime_root=tmp_path,
        persist=True,
        now_ms=1_797_900_000_000,
    )
    monkeypatch.setenv("OM_INBOUND_OPERATIONS_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_TRADE_WRITE_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_ADMIN_OPEN_IDS", "feishu:ou_admin")
    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-r307-hmac-key-0123456789abcdef")

    store = InboundOperationStore(tmp_path / "inbound_ops.sqlite3")

    def _req(text: str) -> BotInboundRequest:
        return BotInboundRequest(
            channel="feishu",
            sender_id="ou_admin",
            conversation_id="chat_r307",
            text=text,
            config_path=str(cfg_path),
            config_key="us",
            reply_context={"runtime_root": str(tmp_path)},
        )

    # Preview operation
    res_prev = execute_explicit_control(
        parse_bot_control_command("/assignment-reserve lx preview-confirm e_r307", accounts=["lx"]),
        request=_req("/assignment-reserve lx preview-confirm e_r307"),
        command_id="in_r307_op",
        operation_store=store,
    )
    assert res_prev.ok is True

    # R3-08: Simulate in-flight confirm (status='confirmed', business commit NOT done yet) -> concurrent retry MUST report in_progress, NOT failed!
    op_row = store.get("in_r307_op")
    assert store.mark_confirmed("in_r307_op", expected_payload_hash=op_row["payload_hash"]) is True
    with pytest.raises(AgentToolError) as exc_info:
        execute_explicit_control(
            parse_bot_control_command("/confirm assignment-reserve in_r307_op", accounts=["lx"]),
            request=_req("/confirm assignment-reserve in_r307_op"),
            command_id="in_r307_concurrent",
            operation_store=store,
        )
    assert exc_info.value.code == "CONFLICT"
    assert exc_info.value.details.get("in_progress") is True
    assert store.get("in_r307_op")["status"] == "confirmed"

    # Now business commit finishes while store stays confirmed (simulating crash before mark_applied)
    payload = op_row["payload"]
    direct_receipt = execute_action_preview(
        preview_id=str(payload["preview_id"]),
        actor="ou_admin",
        channel="feishu",
        sender_id="ou_admin",
        conversation_id="chat_r307",
        operation_id="in_r307_op",
        runtime_root=tmp_path,
        now_ms=1_797_900_001_000,
    )

    # R3-07: Advance clock +2 hours and run list_pending_operations -> MUST NOT mark 'in_r307_op' as failed!
    from datetime import timedelta

    two_hours_later = datetime.now(timezone.utc) + timedelta(hours=2)
    store.list_pending_operations(now=two_hours_later)
    assert store.get("in_r307_op")["status"] == "confirmed"

    # R3-09: Recovery returns the EXACT unwrapped business receipt fields (not {'at_ms', 'receipt', 'request_hash'})!
    res_rec = execute_explicit_control(
        parse_bot_control_command("/confirm assignment-reserve in_r307_op", accounts=["lx"]),
        request=_req("/confirm assignment-reserve in_r307_op"),
        command_id="in_r307_recover",
        operation_store=store,
    )
    assert res_rec.ok is True
    rec_result = res_rec.result["data"]["result"]
    assert "request_hash" not in rec_result
    assert rec_result["action"] == "confirm"
    assert rec_result["operation_id"] == "in_r307_op"
    assert rec_result["confirmed_event_ids"] == ["e_r307"]
    assert rec_result["confirmation_round_id"] == direct_receipt["confirmation_round_id"]
    assert rec_result["preview_id"] == direct_receipt["preview_id"]


def test_r3_10_http_200_empty_or_invalid_json_classified_as_unknown_not_retried(tmp_path: Path):
    """R3-10: FeishuPermanentError(code=None, http_status=200) is classified as 'unknown' and NEVER auto-retried."""
    from src.infrastructure.feishu_bitable import FeishuPermanentError, FeishuPermissionError

    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r310", strike=100.0)]
    t0 = 1_797_900_000_000
    calls: list[int] = []

    def bad_http200_send(**_kwargs):
        calls.append(1)
        raise FeishuPermanentError(
            "invalid json response",
            code=None,
            response={"http_status": 200, "body": ""},
        )

    r1 = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=bad_http200_send,
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0,
        retry_backoff_ms=60_000,
    )
    assert r1["delivery_results"][0]["outcome"] == "unknown"
    assert len(calls) == 1

    # After backoff elapses -> stays unknown_frozen, ZERO duplicate send!
    r2 = run_assignment_cash_notifications(
        account="lx",
        binding=binding,
        trade_events=events,
        send_fn=bad_http200_send,
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path,
        now_ms=t0 + 60_001,
        retry_backoff_ms=60_000,
    )
    assert r2["delivery_results"][0]["status"] == "unknown_frozen"
    assert len(calls) == 1

    # Explicit permission rejection IS 'failed' and retryable after backoff!
    root2 = tmp_path / "perm"
    root2.mkdir()
    perm_calls: list[int] = []

    def perm_then_ok(**_kwargs):
        perm_calls.append(1)
        if len(perm_calls) == 1:
            raise FeishuPermissionError("forbidden", code=99991672, response={"http_status": 403, "body": "{}"})
        return {"outcome": "sent", "message_id": "m_perm_ok"}

    rp1 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=perm_then_ok, patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root2, now_ms=t0, retry_backoff_ms=60_000,
    )
    assert rp1["delivery_results"][0]["outcome"] == "failed"
    rp2 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=perm_then_ok, patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root2, now_ms=t0 + 60_001, retry_backoff_ms=60_000,
    )
    assert rp2["delivery_results"][0]["outcome"] == "sent"
    assert len(perm_calls) == 2


def test_r3_11_assignment_scenario_no_double_deduction_when_put_assigns_between_reads(
    tmp_path: Path, monkeypatch
):
    """R3-11: If a Short Put transitions from open -> assigned between T1 and T2, coherent re-read prevents double deduction."""
    from src.application import portfolio_assignment_scenario as pas
    from src.application.ledger.api import LEDGER_DB_RELATIVE_PATH, refresh_position_lot_projection
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    db_path = (tmp_path / LEDGER_DB_RELATIVE_PATH).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    repo = SQLiteOptionPositionsRepository(db_path)
    ck = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="US.AAPL",
        option_type="put",
        strike=100.0,
        expiration_ymd="2027-06-18",
    )
    open_ev = TradeEvent(
        event_id="e_r311_open",
        event_type="open",
        event_time_ms=1_797_600_000_000,
        contract_key=ck,
        contracts=1,
        price=2.0,
        currency="USD",
        source="test",
        multiplier=100,
        lot_id="lot_r311",
        raw_payload={"fields": {"side": "short", "multiplier": 100}},
    )
    repo.upsert_trade_event(open_ev)
    refresh_position_lot_projection(repo)

    cfg_path = tmp_path / "config.us.json"
    cfg = {
        "_resolved": {"market": "us"},
        "accounts": ["lx"],
        "portfolio": {"source": "futu", "base_currency": "CNY"},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    now_iso = datetime.now(timezone.utc).isoformat()
    p_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 20_000.0},
            "cash_gross_by_currency": {"USD": 20_000.0},
            "position_snapshot_input": {"rows": [], "errors": []},
            "exchange_rates": {"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}},
            "source_observed_at": now_iso,
        },
        account="lx",
        account_id="1001",
    )
    p_ctx.pop("assignment_cash_reserve", None)

    assigned_written = False

    def _load_broker_and_mutate_ledger(**_kwargs):
        nonlocal assigned_written
        if not assigned_written:
            assigned_written = True
            asgn_ev = TradeEvent(
                event_id="e_r311_asgn",
                event_type="assignment",
                event_time_ms=1_797_700_000_000,
                contract_key=ck,
                contracts=1,
                price=0.0,
                currency="USD",
                source="test",
                multiplier=100,
                lot_id="lot_r311",
                target_lot_id="lot_r311",
                raw_payload={
                    "fields": {"side": "short", "multiplier": 100},
                    "stock_settlement": {
                        "side": "buy",
                        "shares": 100,
                        "price": 100.0,
                        "currency": "USD",
                        "clearing_date": "2026-12-22",
                    },
                },
            )
            repo.upsert_trade_event(asgn_ev)
            refresh_position_lot_projection(repo)
        return deepcopy(p_ctx)

    monkeypatch.setattr(pas, "repo_base", lambda: tmp_path)
    monkeypatch.setattr(pas, "load_runtime_config", lambda **_k: (cfg_path, cfg))
    monkeypatch.setattr(pas, "current_exchange_rate_snapshot", lambda **_k: {"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}})
    monkeypatch.setattr(pas, "project_exchange_rate_snapshot", lambda s, **_k: s)
    monkeypatch.setattr(pas, "load_account_portfolio_context", _load_broker_and_mutate_ledger)
    monkeypatch.setattr(
        pas,
        "read_portfolio_valuation_evidence",
        lambda **_k: {
            "status": "complete",
            "holdings": [],
            "warnings": [],
            "freshness": {"status": "fresh", "trust_status": "trusted", "observed_at": now_iso},
            "snapshot": {"observed_at": now_iso, "snapshot_id": "snap-r311"},
        },
    )

    result = pas.query_portfolio_assignment_scenario(accounts=["lx"], scenario="short_put")
    # Single contract MUST only be deducted ONCE -> (20,000 - 10,000) * 7 = 70,000 CNY (NEVER 0)!
    assert Decimal(str(result["cash_coverage"]["ending_cash_gross_cny"])) == Decimal("70000")


def test_r3_12_experience_mode_pipeline_without_shared_state_dir_no_unbound_local():
    """R3-12: Removing duplicate local import ensures unwrapped run_watchlist_pipeline_default has no local resolve_runtime_root."""
    import inspect
    from src.application.pipeline_watchlist import run_watchlist_pipeline_default

    unwrapped = inspect.unwrap(run_watchlist_pipeline_default)
    assert "resolve_runtime_root" not in unwrapped.__code__.co_varnames
    assert "resolve_runtime_root" in unwrapped.__code__.co_names


def test_r3_13_ordinary_candidates_o1_ledger_verification_without_per_symbol_full_replay(
    tmp_path: Path, monkeypatch
):
    """R3-13: Unchanged ledger uses O(1) generation check (0 full replays across 3 symbols) yet catches live undo/drift."""
    import pandas as pd
    from src.application import assignment_cash_reserve_bridge as bridge
    from src.application.sell_put_cash import enrich_sell_put_candidates_with_cash

    _db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r313", strike=100.0, contracts=1,
    )
    cfg = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg)},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    base_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 25_000.0},
            "cash_gross_by_currency": {"USD": 25_000.0},
        },
        account="lx",
        account_id="1001",
    )
    base_ctx.pop("assignment_cash_reserve", None)

    # Test BOTH uninitialized (no reserve DB yet) AND persisted reserve DB paths!
    for persist_flag in (False, True):
        attached = bridge.attach_futu_assignment_cash_reserve(
            context=deepcopy(base_ctx),
            account="lx",
            cfg=cfg,
            base=tmp_path,
            runtime_root=tmp_path,
            data_config=data_cfg,
            persist=persist_flag,
        )
        attached["option_ctx"] = {
            "context_status": "available",
            "decision_snapshot_status": "trusted",
            "decision_state_fingerprint": attached["assignment_cash_reserve"]["ledger_watermark"]["decision_state_fingerprint"],
            "cash_secured_by_symbol_by_ccy": {},
            "cash_secured_total_by_ccy": {},
            "cash_secured_unavailable_by_symbol": {},
        }

        full_replay_calls = 0
        orig_full = bridge.read_coherent_ledger_assignment_snapshot

        def _counting_full(*args, **kwargs):
            nonlocal full_replay_calls
            full_replay_calls += 1
            return orig_full(*args, **kwargs)

        monkeypatch.setattr(bridge, "read_coherent_ledger_assignment_snapshot", _counting_full)

        for sym in ("US.AAPL", "US.MSFT", "US.NVDA"):
            df = pd.DataFrame([{"strike": 100.0, "multiplier": 100, "currency": "USD"}])
            out_df = enrich_sell_put_candidates_with_cash(
                df_labeled=df,
                symbol=sym,
                portfolio_ctx=attached,
                exchange_rate_converter=_converter(),
                runtime_root=tmp_path,
            )
            assert float(out_df.iloc[0]["cash_free_effective_native"]) == 15_000.0
            assert int(out_df.iloc[0]["max_new_contracts"]) == 1

        # ZERO full ledger replays across all 3 symbols when ledger generations did not move!
        assert full_replay_calls == 0
        monkeypatch.setattr(bridge, "read_coherent_ledger_assignment_snapshot", orig_full)

    # Confirming the assignment in reserve DB (ledger untouched!) MUST immediately fail closed on next symbol!
    prev = create_action_preview(
        account="lx", binding="futu:REAL:1001", action="confirm", event_ids=["e_r313"],
        channel="feishu", sender_id="ou_admin", conversation_id="c1", runtime_root=tmp_path, now_ms=1_797_900_000_000,
    )
    execute_action_preview(
        preview_id=prev["preview_id"], actor="ou_admin", channel="feishu",
        sender_id="ou_admin", conversation_id="c1", operation_id="op-r313-confirm",
        runtime_root=tmp_path, now_ms=1_797_900_001_000,
    )
    df_drift = pd.DataFrame([{"strike": 100.0, "multiplier": 100, "currency": "USD"}])
    out_drift = enrich_sell_put_candidates_with_cash(
        df_labeled=df_drift,
        symbol="US.AAPL",
        portfolio_ctx=attached,
        exchange_rate_converter=_converter(),
        runtime_root=tmp_path,
    )
    assert out_drift.iloc[0]["cash_secured_unavailable_reason"] == "cash_position_snapshot_mismatch"
    assert int(out_drift.iloc[0]["max_new_contracts"]) == 0


# ---------------------------------------------------------------------------
# Regression Suite for Code Review R4 Findings (R4-01 .. R4-12)
# ---------------------------------------------------------------------------


def test_r4_01_trade_source_inbox_conflict_and_disappearance_caught_when_main_ledger_unchanged(
    tmp_path: Path,
):
    """R4-01: Sibling trade_intake_inbox conflict or deletion fails closed even when main ledger generations stay unchanged."""
    import sqlite3
    import pandas as pd
    from src.application import assignment_cash_reserve_bridge as bridge
    from src.application.sell_put_cash import enrich_sell_put_candidates_with_cash

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r401", strike=100.0, contracts=1,
    )
    inbox_path = db_path.with_name(db_path.name + ".trade_intake_inbox.sqlite3")
    with sqlite3.connect(inbox_path) as iconn:
        iconn.execute(
            """
            CREATE TABLE trade_inbox (
                inbox_id TEXT PRIMARY KEY,
                broker_deal_key TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                result_reason TEXT,
                payload_version INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        iconn.execute(
            """
            CREATE TABLE trade_inbox_evidence (
                inbox_id TEXT NOT NULL,
                source TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                evidence_id TEXT NOT NULL,
                evidence_json TEXT NOT NULL
            )
            """
        )
        iconn.execute(
            "INSERT INTO trade_inbox VALUES (?, ?, ?, ?, ?, ?)",
            ("inb_1", "deal_1", json.dumps({"account": "lx"}), "queued", "", 1),
        )
        iconn.execute(
            "INSERT INTO trade_inbox_evidence VALUES (?, ?, ?, ?, ?)",
            ("inb_1", "futu", "hash_1", "ev_1", "{}"),
        )
        iconn.commit()

    cfg = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg)},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    base_ctx = cash_portfolio(
        {"cash_by_currency": {"USD": 25_000.0}, "cash_gross_by_currency": {"USD": 25_000.0}},
        account="lx",
        account_id="1001",
    )
    base_ctx.pop("assignment_cash_reserve", None)
    attached = bridge.attach_futu_assignment_cash_reserve(
        context=deepcopy(base_ctx),
        account="lx",
        cfg=cfg,
        base=tmp_path,
        runtime_root=tmp_path,
        data_config=data_cfg,
        persist=False,
    )
    attached["option_ctx"] = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": attached["assignment_cash_reserve"]["ledger_watermark"]["decision_state_fingerprint"],
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {},
    }

    df = pd.DataFrame([{"strike": 100.0, "multiplier": 100, "currency": "USD"}])
    ok_df = enrich_sell_put_candidates_with_cash(
        df_labeled=df, symbol="US.AAPL", portfolio_ctx=attached,
        exchange_rate_converter=_converter(), runtime_root=tmp_path,
    )
    assert int(ok_df.iloc[0]["max_new_contracts"]) == 1

    # Mutate ONLY the sibling inbox (queued -> conflict); main ledger generations stay identical!
    with sqlite3.connect(inbox_path) as iconn:
        iconn.execute(
            "UPDATE trade_inbox SET status = 'conflict', result_reason = 'broker_economic_payload_conflict' WHERE inbox_id = 'inb_1'"
        )
        iconn.commit()

    bad_df = enrich_sell_put_candidates_with_cash(
        df_labeled=df, symbol="US.AAPL", portfolio_ctx=attached,
        exchange_rate_converter=_converter(), runtime_root=tmp_path,
    )
    assert bad_df.iloc[0]["cash_secured_unavailable_reason"] == "cash_position_snapshot_mismatch"
    assert int(bad_df.iloc[0]["max_new_contracts"]) == 0

    # Restoring inbox back to queued recovers; deleting inbox fails closed!
    inbox_path.unlink()
    missing_df = enrich_sell_put_candidates_with_cash(
        df_labeled=df, symbol="US.AAPL", portfolio_ctx=attached,
        exchange_rate_converter=_converter(), runtime_root=tmp_path,
    )
    assert missing_df.iloc[0]["cash_secured_unavailable_reason"] == "cash_position_snapshot_mismatch"
    assert int(missing_df.iloc[0]["max_new_contracts"]) == 0


def test_r4_02_readonly_projection_succeeds_when_reserve_db_exists_with_missing_or_older_baseline(
    tmp_path: Path,
):
    """R4-02: Read-only projection stays valid across candidates/brief when reserve DB has another account or older baseline."""
    import pandas as pd
    from src.application import assignment_cash_reserve_bridge as bridge
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.sell_put_cash import enrich_sell_put_candidates_with_cash

    _db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r402", strike=100.0, contracts=1,
    )
    # Case A: assignment_cash_reserves.sqlite3 exists for ANOTHER account ('other_acct'), NO row for 'lx'!
    observe_assignment_cash_reserves(
        account="other_acct",
        binding="futu:REAL:2002",
        trade_events=[],
        runtime_root=tmp_path,
        persist=True,
        now_ms=1_797_900_000_000,
    )
    assert assignment_db_path(tmp_path).exists()

    cfg = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg)},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    base_ctx = cash_portfolio(
        {"cash_by_currency": {"USD": 20_000.0}, "cash_gross_by_currency": {"USD": 20_000.0}},
        account="lx",
        account_id="1001",
    )
    base_ctx.pop("assignment_cash_reserve", None)

    for case_name in ("missing_account_row", "older_persisted_baseline"):
        if case_name == "older_persisted_baseline":
            # Case B: 'lx' has an OLDER persisted baseline (0 events) while live ledger has the USD 10,000 assignment!
            observe_assignment_cash_reserves(
                account="lx",
                binding="futu:REAL:1001",
                trade_events=[],
                runtime_root=tmp_path,
                persist=True,
                now_ms=1_797_900_001_000,
            )
        attached = bridge.attach_futu_assignment_cash_reserve(
            context=deepcopy(base_ctx),
            account="lx",
            cfg=cfg,
            base=tmp_path,
            runtime_root=tmp_path,
            data_config=data_cfg,
            persist=False,
        )
        assert attached["assignment_cash_reserve"]["reserved_by_currency"] == {"USD": 10_000.0}
        option_ctx = {
            "context_status": "available",
            "decision_snapshot_status": "trusted",
            "decision_state_fingerprint": attached["assignment_cash_reserve"]["ledger_watermark"]["decision_state_fingerprint"],
            "cash_secured_by_symbol_by_ccy": {},
            "cash_secured_total_by_ccy": {},
            "cash_secured_unavailable_by_symbol": {},
            "as_of_utc": "2026-12-28T00:00:00+00:00",
        }
        attached["option_ctx"] = option_ctx

        scalar = sell_put_opening_capacity(
            symbol="US.AAPL", strike=100.0, multiplier=100, currency="USD",
            portfolio_ctx=attached, exchange_rate_converter=_converter(), runtime_root=tmp_path,
        )
        assert scalar["put_cash_capacity_available"] is True, case_name
        assert scalar["put_cash_free"] == 10_000.0, case_name
        assert scalar["max_new_contracts"] == 1, case_name

        df = pd.DataFrame([{"strike": 100.0, "multiplier": 100, "currency": "USD"}])
        batch = enrich_sell_put_candidates_with_cash(
            df_labeled=df, symbol="US.AAPL", portfolio_ctx=attached,
            exchange_rate_converter=_converter(), runtime_root=tmp_path,
        )
        assert float(batch.iloc[0]["cash_free_effective_native"]) == 10_000.0, case_name
        assert int(batch.iloc[0]["max_new_contracts"]) == 1, case_name

        funds, reliable = _build_funds(
            portfolio_context=attached, option_positions_context=option_ctx,
            data_gaps=[], runtime_root=tmp_path,
        )
        assert reliable is True, case_name
        assert funds["option_opening_reliable"] is True, case_name
        assert funds["option_opening_available_by_currency"] == {"USD": 10_000.0}, case_name


def test_r4_03_market_alias_never_shadows_contract_broker_and_mixed_broker_triggers_conflict():
    """R4-03: Top-level market token 'us' cannot mask Longbridge contract_key; Futu+Longbridge mismatch triggers conflict."""
    from domain.domain.ledger.events import validate_trade_event
    from src.application.ledger.event_codec import encode_trade_event_for_storage, trade_event_application_payload

    # 1) Longbridge contract_key + top-level broker='us' -> EXCLUDED (not counted as Futu!)
    lb_ev = TradeEvent(
        event_id="e_lb_us", event_type="assignment", event_time_ms=1_797_700_000_000,
        contract_key=ContractKey.from_values(
            broker="长桥", account="lx", underlying_symbol="US.AAPL",
            option_type="put", strike=100.0, expiration_ymd="2026-12-19",
        ),
        contracts=1, price=0.0, currency="USD", source="longbridge",
        multiplier=100, lot_id="lot_lb_us", target_lot_id="lot_lb_us",
        raw_payload={"fields": {"side": "short", "multiplier": 100}},
    )
    assert validate_trade_event(lb_ev) == []
    lb_payload = json.loads(encode_trade_event_for_storage(lb_ev).event_json)
    lb_payload["broker"] = "us"
    lb_with_us = trade_event_application_payload(lb_payload)
    facts_lb = extract_short_put_assignment_facts([lb_with_us], account="lx", binding="futu:REAL:1001")
    assert facts_lb == {}

    # 2) Futu contract_key + top-level broker='长桥' -> CONFLICT (not silently dropped!)
    futu_ev = TradeEvent(
        event_id="e_mixed", event_type="assignment", event_time_ms=1_797_700_000_000,
        contract_key=ContractKey.from_values(
            broker="富途", account="lx", underlying_symbol="US.AAPL",
            option_type="put", strike=100.0, expiration_ymd="2026-12-19",
        ),
        contracts=1, price=0.0, currency="USD", source="futu",
        multiplier=100, lot_id="lot_mixed", target_lot_id="lot_mixed",
        raw_payload={"fields": {"side": "short", "multiplier": 100}},
    )
    assert validate_trade_event(futu_ev) == []
    mixed_payload = json.loads(encode_trade_event_for_storage(futu_ev).event_json)
    mixed_payload["broker"] = "长桥"
    mixed_ev = trade_event_application_payload(mixed_payload)
    facts_mixed = extract_short_put_assignment_facts([mixed_ev], account="lx", binding="futu:REAL:1001")
    st_mixed = reconcile_assignment_reserves(
        None, facts_mixed, account="lx", binding="futu:REAL:1001", now_ms=1_797_900_000_000, persist=False,
    )
    summary_mixed = assignment_reserve_summary(st_mixed)
    assert "e_mixed" in summary_mixed["conflict_event_ids"]
    assert "USD" in summary_mixed["blocked_currencies"]


def test_r4_04_open_lot_physical_account_excludes_foreign_assignment_and_detects_leg_conflict():
    """R4-04: Open lot futu_account_id/trd_env flows through target_lot_id to exclude foreign accounts & catch conflicts."""
    open_9999 = {
        "event_id": "e_open_9999",
        "event_type": "open",
        "account": "lx",
        "broker": "富途",
        "symbol": "US.AAPL",
        "option_type": "put",
        "side": "short",
        "strike": 100.0,
        "multiplier": 100,
        "contracts": 1,
        "currency": "USD",
        "lot_id": "lot_9999",
        "raw_payload": {"futu_account_id": "9999", "trd_env": "REAL", "fields": {"side": "short"}},
    }
    # Assignment references lot_9999 via top-level target_lot_id, with NO physical account on assignment or settlement
    asgn_9999 = {
        **_assignment_event(event_id="e_asgn_9999", strike=100.0, contracts=1),
        "lot_id": "",
        "target_lot_id": "lot_9999",
    }
    asgn_9999["raw_payload"].pop("stock_settlement", None)
    assert extract_short_put_assignment_facts([open_9999, asgn_9999], account="lx", binding="futu:REAL:1001") == {}

    # Same open lot 9999, but assignment explicitly claims 1001 -> physical_account_conflict!
    asgn_conflict = deepcopy(asgn_9999)
    asgn_conflict["event_id"] = "e_asgn_conflict_open"
    asgn_conflict["raw_payload"]["futu_account_id"] = "1001"
    facts_c = extract_short_put_assignment_facts([open_9999, asgn_conflict], account="lx", binding="futu:REAL:1001")
    summary_c = assignment_reserve_summary(
        reconcile_assignment_reserves(
            None, facts_c, account="lx", binding="futu:REAL:1001", now_ms=1_797_900_000_000, persist=False,
        )
    )
    assert "e_asgn_conflict_open" in summary_c["conflict_event_ids"]
    assert "USD" in summary_c["blocked_currencies"]


def test_r4_05_expired_confirm_recovery_fences_late_executor_preventing_split_brain(
    tmp_path: Path, monkeypatch
):
    """R4-05: Expired confirmed retry fences operation_id in reserve DB so stalled executor cannot still release reserve."""
    import sqlite3
    from datetime import timedelta
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.bot.control.command_parser import parse_bot_control_command
    from src.application.bot.control.contracts import BotInboundRequest
    from src.application.bot.control.inbound_control import execute_explicit_control
    from src.application.bot.control.operation_store import InboundOperationStore

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r405", strike=100.0, contracts=1,
    )
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(
        json.dumps(
            {
                "_generated": {"schema_version": "1.0", "generator": "options-monitor", "source_format": "yaml", "market": "us"},
                "_resolved": {"source_format": "yaml", "market": "us", "runtime_schema": "config-json-v1"},
                "accounts": ["lx"],
                "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
                "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
            }
        ),
        encoding="utf-8",
    )
    snap = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)
    observe_assignment_cash_reserves(
        account="lx", binding="futu:REAL:1001", trade_events=snap["trade_events"],
        ledger_watermark=snap["ledger_watermark"], runtime_root=tmp_path, persist=True, now_ms=1_797_900_000_000,
    )
    monkeypatch.setenv("OM_INBOUND_OPERATIONS_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_TRADE_WRITE_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_ADMIN_OPEN_IDS", "feishu:ou_admin")
    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-r405-hmac-key-0123456789abcdef")

    store = InboundOperationStore(tmp_path / "inbound_ops.sqlite3")

    def _req(text: str) -> BotInboundRequest:
        return BotInboundRequest(
            channel="feishu", sender_id="ou_admin", conversation_id="chat_r405",
            text=text, config_path=str(cfg_path), config_key="us",
            reply_context={"runtime_root": str(tmp_path)},
        )

    assert execute_explicit_control(
        parse_bot_control_command("/assignment-reserve lx preview-confirm e_r405", accounts=["lx"]),
        request=_req("/assignment-reserve lx preview-confirm e_r405"),
        command_id="in_r405_op",
        operation_store=store,
    ).ok is True

    op_row = store.get("in_r405_op")
    assert store.mark_confirmed("in_r405_op", expected_payload_hash=op_row["payload_hash"]) is True
    # Backdate confirmed_at by 65 seconds to simulate stalled executor past 60s lease
    stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=65)).isoformat()
    with sqlite3.connect(store.path) as sconn:
        sconn.execute("UPDATE inbound_pending_operations SET confirmed_at = ? WHERE operation_id = 'in_r405_op'", (stale_ts,))
        sconn.commit()

    # Retry at 65s -> fences operation in reserve DB and marks operation failed!
    with pytest.raises(AgentToolError) as exc_info:
        execute_explicit_control(
            parse_bot_control_command("/confirm assignment-reserve in_r405_op", accounts=["lx"]),
            request=_req("/confirm assignment-reserve in_r405_op"),
            command_id="in_r405_retry_65s",
            operation_store=store,
        )
    assert exc_info.value.code == "CONFLICT"
    assert store.get("in_r405_op")["status"] == "failed"

    # Now stalled first executor wakes up and tries to commit -> MUST BE BLOCKED by reserve DB abort fence!
    with pytest.raises(ValueError, match="operation_aborted_by_recovery"):
        execute_action_preview(
            preview_id=str(op_row["payload"]["preview_id"]),
            actor="ou_admin", channel="feishu", sender_id="ou_admin",
            conversation_id="chat_r405", operation_id="in_r405_op",
            runtime_root=tmp_path, now_ms=1_797_900_070_000,
        )
    # Reserve MUST remain untouched (USD 10,000 still pending!)
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        st_after = read_assignment_state(conn, "lx")
    assert st_after["records"]["e_r405"]["status"] == "pending"


def test_r4_06_lease_expired_send_retains_late_sent_receipt_and_queues_patch_on_confirm(tmp_path: Path):
    """R4-06: Plain lease expiry without admin resolution preserves same-attempt late 'sent' receipt & message_id."""
    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r406", strike=100.0)]
    t0 = 1_797_900_000_000
    lease_ms = 300_000
    patched_msgs: list[str] = []

    def slow_send(**_kwargs):
        # Nested tick at t0 + 301s expires lease to unknown (no admin resolution!)
        nested = run_assignment_cash_notifications(
            account="lx", binding=binding, trade_events=events,
            send_fn=lambda **_: (_ for _ in ()).throw(AssertionError("must not resend")),
            patch_fn=lambda **_: {"outcome": "sent"},
            runtime_root=tmp_path, now_ms=t0 + lease_ms + 1000, send_lease_ms=lease_ms,
        )
        assert nested["delivery_results"][0]["status"] == "unknown_frozen"
        # Concurrent admin confirms the last pending record before slow_send returns!
        prev = create_action_preview(
            account="lx", binding=binding, action="confirm", event_ids=["e_r406"],
            channel="feishu", sender_id="ou_admin", conversation_id="c1",
            runtime_root=tmp_path, now_ms=t0 + lease_ms + 1500,
        )
        execute_action_preview(
            preview_id=prev["preview_id"], actor="ou_admin", channel="feishu",
            sender_id="ou_admin", conversation_id="c1", operation_id="op-r406-confirm",
            runtime_root=tmp_path, now_ms=t0 + lease_ms + 1600,
        )
        return {"outcome": "sent", "message_id": "m_r406_late_success"}

    res = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=slow_send,
        patch_fn=lambda **kw: patched_msgs.append(kw["message_id"]) or {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0, send_lease_ms=lease_ms,
    )
    assert res["delivery_results"][0]["outcome"] == "sent"
    assert res["delivery_results"][0]["card_state"] == "completed"
    assert patched_msgs == ["m_r406_late_success"]
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        row = conn.execute("SELECT status, provider_message_id FROM assignment_notification_deliveries").fetchone()
    assert row["status"] == "sent"
    assert row["provider_message_id"] == "m_r406_late_success"


def test_r4_07_08_transient_route_error_defers_patch_and_late_patch_respects_route_revoked(
    tmp_path: Path, monkeypatch
):
    """R4-07 & R4-08: Transient route load error defers PATCH (not route_revoked); late PATCH receipt cannot overwrite route_revoked."""
    from src.application import notification_delivery_route as ndr
    from src.application.assignment_cash_notification import sweep_pending_card_patches
    from src.application.bot.control.operation_policy import InboundOperationPolicy

    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r407", strike=100.0)]
    t0 = 1_797_900_000_000

    r1 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=lambda **_: {"outcome": "sent", "message_id": "m_r407"},
        patch_fn=lambda **_: {"outcome": "sent"},
        route_key="route_ok", runtime_root=tmp_path, now_ms=t0,
    )
    card_id = r1["delivery_results"][0]["card_id"]
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        rec = read_assignment_state(conn, "lx")["records"]["e_r407"]

    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-r407-hmac-key-0123456789abcdef")
    admin_policy = InboundOperationPolicy(
        operations_enabled=True, trade_write_enabled=True, symbol_write_enabled=False,
        upgrade_write_enabled=False, model_write_enabled=False, monitor_run_enabled=False,
        admin_senders=("feishu:ou_admin",),
    )

    # R4-07: Transient OSError in route resolution -> MUST defer (keep patch_pending), NEVER mark route_revoked!
    orig_resolve = ndr.resolve_notification_delivery_routes
    monkeypatch.setattr(ndr, "resolve_notification_delivery_routes", lambda **_k: (_ for _ in ()).throw(OSError("temp_io")))
    res_cb = handle_assignment_card_callback(
        callback_value={
            "card_id": card_id, "card_version": 1, "action": "confirm",
            "event_ids": ["e_r407"],
            "expected_versions": {"e_r407": rec["state_version"]},
            "expected_evidence_fingerprints": {"e_r407": rec["evidence_fingerprint"]},
        },
        sender_id="ou_admin", allowed_senders="ou_admin", operation_id="op-r407-cb",
        operation_policy=admin_policy,
        config={"notifications": {"enabled": True}},
        expected_binding=binding, ledger_trade_events=events,
        patch_fn=lambda **_: (_ for _ in ()).throw(AssertionError("must not patch on route resolution error")),
        runtime_root=tmp_path, now_ms=t0 + 1000,
    )
    assert res_cb["patch_results"][0]["outcome"] == "deferred"
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        assert conn.execute(
            "SELECT card_state FROM assignment_notification_cards WHERE card_id = ?", (card_id,)
        ).fetchone()[0] == "patch_pending"
    monkeypatch.setattr(ndr, "resolve_notification_delivery_routes", orig_resolve)

    # R4-08: Now in-flight PATCH gets superseded by route_revoked during execution -> late timeout/sent MUST preserve route_revoked!
    def patch_with_nested_revoke(**_kwargs):
        sweep_pending_card_patches(
            account="lx",
            patch_fn=lambda **_: {"outcome": "sent"},
            allowed_route_keys=["route_new_only"],
            runtime_root=tmp_path,
            now_ms=t0 + 2500,
        )
        return {"outcome": "unknown"}

    sw = sweep_pending_card_patches(
        account="lx",
        patch_fn=patch_with_nested_revoke,
        allowed_route_keys=["route_ok"],
        runtime_root=tmp_path,
        now_ms=t0 + 2000,
    )
    assert sw[0]["card_state"] == "route_revoked"
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        row = conn.execute(
            "SELECT card_state, next_patch_at_ms FROM assignment_notification_cards WHERE card_id = ?", (card_id,)
        ).fetchone()
    assert row["card_state"] == "route_revoked"
    assert row["next_patch_at_ms"] is None


def test_r4_09_10_12_evidence_scope_validation_jitter_isolation_and_skip_confirmed_history(tmp_path: Path):
    """R4-09/10/12: Cross-account flows rejected; transient timeouts surface without flapping reminders; confirmed skips historical reads."""
    from src.application.assignment_cash_notification import (
        dispatch_assignment_cash_notifications_for_account,
    )

    _db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r409", strike=100.0, contracts=1,
    )
    cfg = {
        "_resolved": {"market": "us"},
        "notifications": {"enabled": True, "routes": []},
        "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL", "host": "offline"}}
        },
    }
    sent_cards: list[dict[str, Any]] = []

    def send_fn(**kw):
        sent_cards.append(kw)
        return {"outcome": "sent", "message_id": f"m_{len(sent_cards)}"}

    # R4-09: Cross-account / wrong-env / wrong-date row MUST be rejected as scope conflict!
    class BadScopeGW:
        def get_cash_flows(self, **_kwargs):
            return [
                {"cashflow_id": "cf_foreign", "acc_id": "9999", "trd_env": "SIMULATE", "clearing_date": "2026-10-12", "currency": "USD", "amount": -10000.0}
            ]

    r_scope = dispatch_assignment_cash_notifications_for_account(
        base=tmp_path, config=cfg, account="lx", runtime_root=tmp_path, data_config=data_cfg,
        send_fn=send_fn, patch_fn=lambda **_: {"outcome": "sent"},
        evidence_gateway=BadScopeGW(), now_ms=1_797_900_000_000,
    )
    assert r_scope["evidence_fetch_status"] == "error"
    assert "cash_flow_scope_conflict" in str(r_scope.get("evidence_fetch_error") or "")
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        st_scope = read_assignment_state(conn, "lx")
    assert st_scope["records"]["e_r409"]["broker_evidence"].get("cash_flow_count", 0) == 0

    # R4-10: Cycle 1 normal -> Cycle 2 TimeoutError -> Cycle 3 None -> Cycle 4 identical normal -> NO flapping evidence_changed!
    root2 = tmp_path / "jitter"
    root2.mkdir()
    _db2, data_cfg2, repo2 = _seed_sqlite_ledger_with_assignment(
        root2, account="lx", event_id="e_r410", strike=100.0, contracts=1,
    )
    cfg2 = {
        **cfg,
        "portfolio": {"source": "futu", "data_config": str(data_cfg2), "base_currency": "CNY"},
    }
    sent2: list[dict[str, Any]] = []
    gw_calls = 0

    class StepGW:
        def __init__(self, mode: str):
            self.mode = mode

        def get_cash_flows(self, **_kwargs):
            nonlocal gw_calls
            gw_calls += 1
            if self.mode == "timeout":
                raise TimeoutError("broker_slow")
            if self.mode == "none":
                return None
            return [{"cashflow_id": "cf_ok", "acc_id": "1001", "trd_env": "REAL", "clearing_date": "2026-12-22", "currency": "USD", "amount": -10000.0}]

    def send2(**kw):
        sent2.append(kw)
        return {"outcome": "sent", "message_id": f"m2_{len(sent2)}"}

    c1 = dispatch_assignment_cash_notifications_for_account(
        base=root2, config=cfg2, account="lx", runtime_root=root2, data_config=data_cfg2,
        send_fn=send2, patch_fn=lambda **_: {"outcome": "sent"},
        evidence_gateway=StepGW("ok"), now_ms=1_797_900_000_000,
    )
    assert c1["evidence_fetch_status"] == "ok"
    assert len(sent2) == 1

    c2 = dispatch_assignment_cash_notifications_for_account(
        base=root2, config=cfg2, account="lx", runtime_root=root2, data_config=data_cfg2,
        send_fn=send2, patch_fn=lambda **_: {"outcome": "sent"},
        evidence_gateway=StepGW("timeout"), now_ms=1_797_900_060_000,
    )
    assert c2["evidence_fetch_status"] == "error"
    assert "TimeoutError" in str(c2.get("evidence_fetch_error") or "")
    assert len(sent2) == 1  # NO spurious evidence_changed!

    c3 = dispatch_assignment_cash_notifications_for_account(
        base=root2, config=cfg2, account="lx", runtime_root=root2, data_config=data_cfg2,
        send_fn=send2, patch_fn=lambda **_: {"outcome": "sent"},
        evidence_gateway=StepGW("none"), now_ms=1_797_900_120_000,
    )
    assert c3["evidence_fetch_status"] == "error"
    assert "cash_flow_invalid_response" in str(c3.get("evidence_fetch_error") or "")
    assert len(sent2) == 1

    c4 = dispatch_assignment_cash_notifications_for_account(
        base=root2, config=cfg2, account="lx", runtime_root=root2, data_config=data_cfg2,
        send_fn=send2, patch_fn=lambda **_: {"outcome": "sent"},
        evidence_gateway=StepGW("ok"), now_ms=1_797_900_180_000,
    )
    assert c4["evidence_fetch_status"] == "ok"
    assert len(sent2) == 1  # Recovery with identical flows MUST NOT re-trigger!

    # R4-12: Confirm the assignment -> subsequent cycles MUST NOT query historical clearing dates!
    prev = create_action_preview(
        account="lx", binding="futu:REAL:1001", action="confirm", event_ids=["e_r410"],
        channel="feishu", sender_id="ou_admin", conversation_id="c1",
        runtime_root=root2, now_ms=1_797_900_200_000,
    )
    execute_action_preview(
        preview_id=prev["preview_id"], actor="ou_admin", channel="feishu",
        sender_id="ou_admin", conversation_id="c1", operation_id="op-r412-confirm",
        runtime_root=root2, now_ms=1_797_900_201_000,
    )
    calls_before = gw_calls
    for step_idx in range(2):
        c_done = dispatch_assignment_cash_notifications_for_account(
            base=root2, config=cfg2, account="lx", runtime_root=root2, data_config=data_cfg2,
            send_fn=send2, patch_fn=lambda **_: {"outcome": "sent"},
            evidence_gateway=StepGW("ok"), now_ms=1_797_900_300_000 + step_idx * 60_000,
        )
        assert c_done["evidence_fetch_status"] == "skipped_no_pending_or_conflict"
    assert gw_calls == calls_before


def test_r4_11_assignment_scenario_continuous_drift_downgrades_status_and_emits_warning(
    tmp_path: Path, monkeypatch
):
    """R4-11: Continuous ledger drift across retry leaves cash None AND downgrades top-level status to partial with warning."""
    from src.application import portfolio_assignment_scenario as pas
    from src.application import assignment_cash_reserve_bridge as bridge
    from src.application.ledger.api import LEDGER_DB_RELATIVE_PATH, refresh_position_lot_projection
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    db_path = (tmp_path / LEDGER_DB_RELATIVE_PATH).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    repo = SQLiteOptionPositionsRepository(db_path)
    ck = ContractKey.from_values(
        broker="futu", account="lx", underlying_symbol="US.AAPL",
        option_type="put", strike=100.0, expiration_ymd="2027-06-18",
    )
    repo.upsert_trade_event(
        TradeEvent(
            event_id="e_r411_open", event_type="open", event_time_ms=1_797_600_000_000,
            contract_key=ck, contracts=1, price=2.0, currency="USD", source="test",
            multiplier=100, lot_id="lot_r411", raw_payload={"fields": {"side": "short", "multiplier": 100}},
        )
    )
    refresh_position_lot_projection(repo)

    cfg_path = tmp_path / "config.us.json"
    cfg = {
        "_resolved": {"market": "us"},
        "accounts": ["lx"],
        "portfolio": {"source": "futu", "base_currency": "CNY"},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    now_iso = datetime.now(timezone.utc).isoformat()
    p_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 20_000.0},
            "cash_gross_by_currency": {"USD": 20_000.0},
            "position_snapshot_input": {"rows": [], "errors": []},
            "exchange_rates": {"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}},
            "source_observed_at": now_iso,
        },
        account="lx",
        account_id="1001",
    )
    p_ctx.pop("assignment_cash_reserve", None)

    # Simulate continuous drift: attach_futu_assignment_cash_reserve always returns cash_position_snapshot_mismatch!
    def _always_drift(*, context, account, **_kwargs):
        return {
            **dict(context),
            "assignment_cash_reserve": {
                "status": "unavailable",
                "reason": "cash_position_snapshot_mismatch",
                "account": account,
                "binding": "futu:REAL:1001",
                "reserved_by_currency": {},
                "blocked_currencies": [],
            },
        }

    monkeypatch.setattr(pas, "repo_base", lambda: tmp_path)
    monkeypatch.setattr(pas, "load_runtime_config", lambda **_k: (cfg_path, cfg))
    monkeypatch.setattr(pas, "current_exchange_rate_snapshot", lambda **_k: {"rates": {"USDCNY": 7.0, "HKDCNY": 0.9}})
    monkeypatch.setattr(pas, "project_exchange_rate_snapshot", lambda s, **_k: s)
    monkeypatch.setattr(pas, "load_account_portfolio_context", lambda **_k: deepcopy(p_ctx))
    monkeypatch.setattr(bridge, "attach_futu_assignment_cash_reserve", _always_drift)
    monkeypatch.setattr(
        pas,
        "read_portfolio_valuation_evidence",
        lambda **_k: {
            "status": "complete",
            "holdings": [],
            "warnings": [],
            "freshness": {"status": "fresh", "trust_status": "trusted", "observed_at": now_iso},
            "snapshot": {"observed_at": now_iso, "snapshot_id": "snap-r411"},
        },
    )

    res = pas.query_portfolio_assignment_scenario(accounts=["lx"], scenario="short_put")
    assert res["cash_coverage"]["ending_cash_gross_cny"] is None
    assert res["status"] != "complete"
    assert res["status"] == "partial"
    assert any("cash_position_snapshot_mismatch" in str(w) for w in (res.get("warnings") or []))


# ---------------------------------------------------------------------------
# Regression Suite for Code Review R5 Findings (R5-01 .. R5-14)
# ---------------------------------------------------------------------------


def test_r5_01_08_inbox_seqlock_catches_mid_attach_conflict_and_avoids_inbox_table_scan(
    tmp_path: Path, monkeypatch
):
    """R5-01 & R5-08: Seqlock catches mid-snapshot inbox conflict; stable 1000-row inbox uses O(1) header check (0 inbox SQL queries)."""
    import sqlite3
    import pandas as pd
    from src.application import assignment_cash_reserve_bridge as bridge
    from src.application.ledger import assignment_snapshot as snap_mod
    from src.application.sell_put_cash import enrich_sell_put_candidates_with_cash

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r501", strike=100.0, contracts=1,
    )
    inbox_path = db_path.with_name(db_path.name + ".trade_intake_inbox.sqlite3")
    with sqlite3.connect(inbox_path) as iconn:
        iconn.execute(
            """
            CREATE TABLE trade_inbox (
                inbox_id TEXT PRIMARY KEY,
                broker_deal_key TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                result_reason TEXT,
                payload_version INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        iconn.execute(
            """
            CREATE TABLE trade_inbox_evidence (
                inbox_id TEXT NOT NULL,
                source TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                evidence_id TEXT NOT NULL,
                evidence_json TEXT NOT NULL
            )
            """
        )
        iconn.execute(
            "INSERT INTO trade_inbox VALUES (?, ?, ?, ?, ?, ?)",
            ("inb_lx", "deal_lx", json.dumps({"account": "lx"}), "queued", "", 1),
        )
        iconn.execute(
            "INSERT INTO trade_inbox_evidence VALUES (?, ?, ?, ?, ?)",
            ("inb_lx", "futu", "h_lx", "ev_lx", "{}"),
        )
        for i in range(999):
            iconn.execute(
                "INSERT INTO trade_inbox VALUES (?, ?, ?, ?, ?, ?)",
                (f"inb_other_{i}", f"deal_o_{i}", json.dumps({"account": "other"}), "queued", "", 1),
            )
        iconn.commit()

    cfg = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg)},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    base_ctx = cash_portfolio(
        {"cash_by_currency": {"USD": 25_000.0}, "cash_gross_by_currency": {"USD": 25_000.0}},
        account="lx",
        account_id="1001",
    )
    base_ctx.pop("assignment_cash_reserve", None)

    # R5-08: Attach cleanly, then enrich 3 symbols and assert 0 SQLite connections to inbox DB!
    attached = bridge.attach_futu_assignment_cash_reserve(
        context=deepcopy(base_ctx), account="lx", cfg=cfg, base=tmp_path,
        runtime_root=tmp_path, data_config=data_cfg, persist=False,
    )
    attached["option_ctx"] = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": attached["assignment_cash_reserve"]["ledger_watermark"]["decision_state_fingerprint"],
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {},
    }
    inbox_sql_opens = 0
    orig_connect = snap_mod.sqlite3.connect

    def _counting_connect(target, *args, **kwargs):
        nonlocal inbox_sql_opens
        if "trade_intake_inbox" in str(target):
            inbox_sql_opens += 1
        return orig_connect(target, *args, **kwargs)

    monkeypatch.setattr(snap_mod.sqlite3, "connect", _counting_connect)
    df = pd.DataFrame([{"strike": 100.0, "multiplier": 100, "currency": "USD"}])
    for sym in ("US.AAPL", "US.MSFT", "US.NVDA"):
        out = enrich_sell_put_candidates_with_cash(
            df_labeled=df, symbol=sym, portfolio_ctx=attached,
            exchange_rate_converter=_converter(), runtime_root=tmp_path,
        )
        assert int(out.iloc[0]["max_new_contracts"]) == 1
    assert inbox_sql_opens == 0
    monkeypatch.setattr(snap_mod.sqlite3, "connect", orig_connect)

    # R5-01: Mutate inbox queued -> conflict RIGHT BETWEEN source-constraints read and tok_after!
    orig_dec = snap_mod.decision_state_snapshot_from_locked_rows
    mutated_once = [False]

    def _mutating_decision_snapshot(*args, **kwargs):
        res = orig_dec(*args, **kwargs)
        if not mutated_once[0]:
            mutated_once[0] = True
            with sqlite3.connect(inbox_path) as iconn:
                iconn.execute(
                    "UPDATE trade_inbox SET status = 'conflict', result_reason = 'broker_economic_payload_conflict' WHERE inbox_id = 'inb_lx'"
                )
                iconn.commit()
        return res

    monkeypatch.setattr(snap_mod, "decision_state_snapshot_from_locked_rows", _mutating_decision_snapshot)
    attached_race = bridge.attach_futu_assignment_cash_reserve(
        context=deepcopy(base_ctx), account="lx", cfg=cfg, base=tmp_path,
        runtime_root=tmp_path, data_config=data_cfg, persist=False,
    )
    # Seqlock caught the mid-snapshot conflict and failed closed!
    assert attached_race["assignment_cash_reserve"]["status"] == "unavailable"
    assert "source_untrusted" in str(attached_race["assignment_cash_reserve"]["reason"])


def test_r5_02_03_default_open_lot_id_ownership_backfill_reassignment_and_void_closure(tmp_path: Path):
    """R5-02 & R5-03: Default lot_{event_id} open identity excludes foreign account; backfill reassignment & void cleanly close tracked reserves."""
    from src.application.ledger.event_codec import encode_trade_event_for_storage, trade_event_application_payload

    # R5-02: Official open event with lot_id=None (default lot_id = 'lot_op_9999') on physical account 9999!
    ck = ContractKey.from_values(
        broker="futu", account="lx", underlying_symbol="US.AAPL",
        option_type="put", strike=100.0, expiration_ymd="2026-12-19",
    )
    open_9999 = TradeEvent(
        event_id="op_9999", event_type="open", event_time_ms=1_797_600_000_000,
        contract_key=ck, contracts=1, price=2.0, currency="USD", source="futu",
        multiplier=100, lot_id=None,
        raw_payload={"futu_account_id": "9999", "trd_env": "REAL", "fields": {"side": "short", "multiplier": 100}},
    )
    asgn_9999 = TradeEvent(
        event_id="asgn_9999", event_type="assignment", event_time_ms=1_797_700_000_000,
        contract_key=ck, contracts=1, price=0.0, currency="USD", source="futu",
        multiplier=100, lot_id="lot_op_9999", target_lot_id="lot_op_9999",
        raw_payload={"fields": {"side": "short", "multiplier": 100}},
    )
    decoded_pair = [
        trade_event_application_payload(json.loads(encode_trade_event_for_storage(open_9999).event_json)),
        trade_event_application_payload(json.loads(encode_trade_event_for_storage(asgn_9999).event_json)),
    ]
    assert extract_short_put_assignment_facts(decoded_pair, account="lx", binding="futu:REAL:1001") == {}

    # R5-03: Persist tracked reserve on 1001 when open lot lacked physical account -> backfill 9999 -> recover or void closes it!
    open_unknown = TradeEvent(
        event_id="op_backfill", event_type="open", event_time_ms=1_797_600_000_000,
        contract_key=ck, contracts=1, price=2.0, currency="USD", source="futu",
        multiplier=100, lot_id="lot_backfill",
        raw_payload={"fields": {"side": "short", "multiplier": 100}},
    )
    asgn_backfill = TradeEvent(
        event_id="asgn_backfill", event_type="assignment", event_time_ms=1_797_700_000_000,
        contract_key=ck, contracts=1, price=0.0, currency="USD", source="futu",
        multiplier=100, lot_id="lot_backfill", target_lot_id="lot_backfill",
        raw_payload={"fields": {"side": "short", "multiplier": 100}},
    )
    ev_t1 = [
        trade_event_application_payload(json.loads(encode_trade_event_for_storage(open_unknown).event_json)),
        trade_event_application_payload(json.loads(encode_trade_event_for_storage(asgn_backfill).event_json)),
    ]
    s1 = observe_assignment_cash_reserves(
        account="lx", binding="futu:REAL:1001", trade_events=ev_t1,
        runtime_root=tmp_path, persist=True, now_ms=1_797_900_000_000,
    )
    assert s1["reserved_by_currency"] == {"USD": 10_000.0}

    # Backfill open lot with physical account 9999 -> transitions to conflict(ownership_reassigned)!
    open_backfilled = TradeEvent(
        event_id="op_backfill", event_type="open", event_time_ms=1_797_600_000_000,
        contract_key=ck, contracts=1, price=2.0, currency="USD", source="futu",
        multiplier=100, lot_id="lot_backfill",
        raw_payload={"futu_account_id": "9999", "trd_env": "REAL", "fields": {"side": "short", "multiplier": 100}},
    )
    ev_t2 = [
        trade_event_application_payload(json.loads(encode_trade_event_for_storage(open_backfilled).event_json)),
        trade_event_application_payload(json.loads(encode_trade_event_for_storage(asgn_backfill).event_json)),
    ]
    s2 = observe_assignment_cash_reserves(
        account="lx", binding="futu:REAL:1001", trade_events=ev_t2,
        runtime_root=tmp_path, persist=True, now_ms=1_797_900_001_000,
    )
    assert "asgn_backfill" in s2["conflict_event_ids"]

    # Path A: Operator audibly dismisses ownership_reassigned via recover_to_pending!
    root_a = tmp_path / "dismiss"
    root_a.mkdir()
    observe_assignment_cash_reserves(
        account="lx", binding="futu:REAL:1001", trade_events=ev_t1,
        runtime_root=root_a, persist=True, now_ms=1_797_900_000_000,
    )
    observe_assignment_cash_reserves(
        account="lx", binding="futu:REAL:1001", trade_events=ev_t2,
        runtime_root=root_a, persist=True, now_ms=1_797_900_001_000,
    )
    prev_rec = create_action_preview(
        account="lx", binding="futu:REAL:1001", action="recover_to_pending", event_ids=["asgn_backfill"],
        channel="feishu", sender_id="ou_admin", conversation_id="c1",
        runtime_root=root_a, now_ms=1_797_900_002_000,
    )
    dismissed = execute_action_preview(
        preview_id=prev_rec["preview_id"], actor="ou_admin", channel="feishu",
        sender_id="ou_admin", conversation_id="c1", operation_id="op-dismiss-reassigned",
        expected_binding="futu:REAL:1001", ledger_trade_events=ev_t2,
        require_live_verification=True, runtime_root=root_a, now_ms=1_797_900_003_000,
    )
    assert dismissed["summary"]["reserved_by_currency"] == {}
    assert dismissed["summary"]["conflict_event_ids"] == []

    # Path B: Authoritative void AFTER backfill 9999 automatically closes the reserve to voided!
    void_ev = TradeEvent(
        event_id="void_backfill", event_type="void", event_time_ms=1_797_800_000_000,
        contract_key=ck, contracts=1, price=0.0, currency="USD", source="futu",
        multiplier=100, target_event_id="asgn_backfill",
        raw_payload={"target_event_id": "asgn_backfill"},
    )
    ev_t3 = [
        *ev_t2,
        trade_event_application_payload(json.loads(encode_trade_event_for_storage(void_ev).event_json)),
    ]
    s3 = observe_assignment_cash_reserves(
        account="lx", binding="futu:REAL:1001", trade_events=ev_t3,
        runtime_root=tmp_path, persist=True, now_ms=1_797_900_004_000,
    )
    assert s3["reserved_by_currency"] == {}
    assert s3["conflict_event_ids"] == []
    assert s3["pending_event_ids"] == []


def test_r5_04_aborted_operations_survive_periodic_sync_for_resolve_delivery(tmp_path: Path):
    """R5-04: aborted_operations persists across periodic observe_assignment_cash_reserves syncs."""
    from src.application.assignment_cash_notification import resolve_unknown_delivery
    from src.application.assignment_cash_reserve import fence_or_read_operation_in_reserve_store

    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r504", strike=100.0)]
    t0 = 1_797_900_000_000
    r1 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=lambda **_: {"outcome": "unknown"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0,
    )
    dlv_id = r1["delivery_results"][0]["delivery_id"]

    # Fence operation as aborted in reserve store
    outcome, _ = fence_or_read_operation_in_reserve_store(
        account="lx", operation_id="op_aborted_dlv", runtime_root=tmp_path, now_ms=t0 + 1000,
    )
    assert outcome == "aborted"

    # Run a full periodic sync -> MUST preserve aborted_operations!
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=events,
        runtime_root=tmp_path, persist=True, now_ms=t0 + 2000,
    )

    # Late resolve_unknown_delivery with the aborted operation_id MUST STILL BE REJECTED!
    with pytest.raises(ValueError, match="operation_aborted_by_recovery"):
        resolve_unknown_delivery(
            account="lx", delivery_id=dlv_id, resolution="confirm_sent",
            actor="ou_admin", operation_id="op_aborted_dlv",
            provider_message_id="m_late", runtime_root=tmp_path, now_ms=t0 + 3000,
        )


def test_r5_05_retry_attempt_lease_expiry_retains_late_sent_receipt_despite_prior_error(tmp_path: Path):
    """R5-05: Second-attempt retry clears prior last_error and sets lease_expired=1 so late sent receipt is preserved."""
    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r505", strike=100.0)]
    t0 = 1_797_900_000_000
    lease_ms = 60_000

    # Attempt 1 fails with explicit error text 'hard_err'
    r1 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=lambda **_: {"outcome": "failed", "error": "hard_err"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0, retry_backoff_ms=60_000, send_lease_ms=lease_ms,
    )
    assert r1["delivery_results"][0]["outcome"] == "failed"

    # Attempt 2 starts after backoff, expires via nested tick, then returns sent + message_id!
    def retry_slow_send(**_kwargs):
        nested = run_assignment_cash_notifications(
            account="lx", binding=binding, trade_events=events,
            send_fn=lambda **_: (_ for _ in ()).throw(AssertionError("must not resend")),
            patch_fn=lambda **_: {"outcome": "sent"},
            runtime_root=tmp_path, now_ms=t0 + 62_000 + lease_ms + 1000,
            retry_backoff_ms=60_000, send_lease_ms=lease_ms,
        )
        assert nested["delivery_results"][0]["status"] == "unknown_frozen"
        return {"outcome": "sent", "message_id": "m_retry_2_ok"}

    r2 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=retry_slow_send,
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + 62_000, retry_backoff_ms=60_000, send_lease_ms=lease_ms,
    )
    assert r2["delivery_results"][0]["outcome"] == "sent"
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        row = conn.execute("SELECT status, provider_message_id, attempt_count, lease_expired FROM assignment_notification_deliveries").fetchone()
    assert row["status"] == "sent"
    assert row["provider_message_id"] == "m_retry_2_ok"
    assert row["attempt_count"] == 2
    assert row["lease_expired"] == 0


def test_r5_06_fetch_health_jitter_never_bumps_card_version_or_breaks_inflight_buttons(
    tmp_path: Path, monkeypatch
):
    """R5-06: Transient fetch error during in-flight send or serial jitter never bumps card_version or breaks buttons."""
    from src.application.bot.control.operation_policy import InboundOperationPolicy

    binding = "futu:REAL:1001"
    events = [_assignment_event(event_id="e_r506", strike=100.0)]
    t0 = 1_797_900_000_000
    patch_calls: list[dict[str, Any]] = []

    def inflight_send_with_fetch_error(**_kwargs):
        # Simulate another sync observing a transient fetch error while card v1 is in-flight!
        observe_assignment_cash_reserves(
            account="lx", binding=binding, trade_events=events,
            broker_evidence_by_event_id={
                "e_r506": {"read_only": True, "fetch_status": "error", "errors": ["cash_flow_read_failed:2026-12-22:TimeoutError"]}
            },
            runtime_root=tmp_path, persist=True, now_ms=t0 + 500,
        )
        return {"outcome": "sent", "message_id": "m_r506"}

    r1 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=events,
        send_fn=inflight_send_with_fetch_error,
        patch_fn=lambda **kw: patch_calls.append(kw) or {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0,
    )
    card_id = r1["delivery_results"][0]["card_id"]
    # Card version MUST remain 1, zero spurious PATCHes!
    assert patch_calls == []
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        card = conn.execute("SELECT card_version, card_state FROM assignment_notification_cards WHERE card_id = ?", (card_id,)).fetchone()
        rec = read_assignment_state(conn, "lx")["records"]["e_r506"]
    assert card["card_version"] == 1
    assert card["card_state"] == "active"

    # Clicking confirm button on card v1 MUST SUCCEED!
    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-r506-hmac-key-0123456789abcdef")
    admin_policy = InboundOperationPolicy(
        operations_enabled=True, trade_write_enabled=True, symbol_write_enabled=False,
        upgrade_write_enabled=False, model_write_enabled=False, monitor_run_enabled=False,
        admin_senders=("feishu:ou_admin",),
    )
    cb = handle_assignment_card_callback(
        callback_value={
            "card_id": card_id, "card_version": 1, "action": "confirm",
            "event_ids": ["e_r506"],
            "expected_versions": {"e_r506": rec["state_version"]},
            "expected_evidence_fingerprints": {"e_r506": rec["evidence_fingerprint"]},
        },
        sender_id="ou_admin", allowed_senders="ou_admin", operation_id="op-r506-click",
        operation_policy=admin_policy, expected_binding=binding, ledger_trade_events=events,
        allowed_route_keys=["default"],
        patch_fn=lambda **kw: patch_calls.append(kw) or {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + 2000,
    )
    assert cb["confirmed_event_ids"] == ["e_r506"]


def test_r5_07_periodic_sync_catching_up_same_projection_passes_verification(tmp_path: Path):
    """R5-07: If periodic sync persists the exact same read-only projection before consumption, consumers still pass."""
    from src.application import assignment_cash_reserve_bridge as bridge
    from src.application.daily_decision_brief_service import _build_funds

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r507", strike=100.0, contracts=1,
    )
    # Older empty baseline in reserve DB
    observe_assignment_cash_reserves(
        account="lx", binding="futu:REAL:1001", trade_events=[],
        runtime_root=tmp_path, persist=True, now_ms=1_797_900_000_000,
    )
    cfg = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg)},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    base_ctx = cash_portfolio(
        {"cash_by_currency": {"USD": 20_000.0}, "cash_gross_by_currency": {"USD": 20_000.0}},
        account="lx",
        account_id="1001",
    )
    base_ctx.pop("assignment_cash_reserve", None)
    attached = bridge.attach_futu_assignment_cash_reserve(
        context=deepcopy(base_ctx), account="lx", cfg=cfg, base=tmp_path,
        runtime_root=tmp_path, data_config=data_cfg, persist=False,
    )
    option_ctx = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": attached["assignment_cash_reserve"]["ledger_watermark"]["decision_state_fingerprint"],
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {},
        "as_of_utc": "2026-12-28T00:00:00+00:00",
    }
    attached["option_ctx"] = option_ctx

    # Now periodic sync catches up and persists the EXACT same ledger assignment into reserve DB!
    snap = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)
    observe_assignment_cash_reserves(
        account="lx", binding="futu:REAL:1001", trade_events=snap["trade_events"],
        ledger_watermark=snap["ledger_watermark"], runtime_root=tmp_path, persist=True, now_ms=1_797_900_005_000,
    )

    cap = sell_put_opening_capacity(
        symbol="US.AAPL", strike=100.0, multiplier=100, currency="USD",
        portfolio_ctx=attached, exchange_rate_converter=_converter(), runtime_root=tmp_path,
    )
    assert cap["put_cash_capacity_available"] is True
    assert cap["put_cash_free"] == 10_000.0
    funds, reliable = _build_funds(
        portfolio_context=attached, option_positions_context=option_ctx,
        data_gaps=[], runtime_root=tmp_path,
    )
    assert reliable is True
    assert funds["option_opening_reliable"] is True
    assert funds["option_opening_available_by_currency"] == {"USD": 10_000.0}


def test_r5_09_10_11_currency_required_alias_conflict_scope_change_and_order_invariance(tmp_path: Path):
    """R5-09/10/11: Missing currency unattributed; alias conflict rejected; first error != empty; scope change clears old evidence; order invariant."""
    from src.application.assignment_cash_notification import _build_per_event_broker_evidence

    ev_usd = _assignment_event(
        event_id="e_usd", symbol="US.AAPL", currency="USD", strike=100.0,
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "clearing_date": "2026-12-22", "order_id": "ord_1"},
    )
    ev_hkd = _assignment_event(
        event_id="e_hkd", symbol="HK.00700", currency="HKD", strike=300.0, multiplier=100,
        stock_settlement={"side": "buy", "shares": 100, "price": 300.0, "currency": "HKD", "clearing_date": "2026-12-22", "order_id": "ord_2"},
    )
    facts = extract_short_put_assignment_facts([ev_usd, ev_hkd], account="lx", binding="futu:REAL:1001")

    # R5-09: Row without currency + row with conflicting aliases (acc_id=1001 vs account_id=9999)
    class MixedBadGW:
        def get_cash_flows(self, **_k):
            return [
                {"cashflow_id": "cf_noccy", "acc_id": "1001", "trd_env": "REAL", "clearing_date": "2026-12-22", "amount": -10000.0},
                {"cashflow_id": "cf_alias", "acc_id": "1001", "account_id": "9999", "trd_env": "REAL", "environment": "SIMULATE", "clearing_date": "2026-12-22", "currency": "USD", "amount": -10000.0},
            ]

    ev_map = _build_per_event_broker_evidence(facts, gateway=MixedBadGW(), account_id="1001", environment="REAL")
    assert ev_map["e_usd"]["cash_flow_count"] == 0
    assert ev_map["e_hkd"]["cash_flow_count"] == 0
    assert ev_map["e_usd"]["unattributed_missing_currency_count"] == 1
    assert ev_map["e_usd"]["fetch_status"] == "error"

    # R5-10: First fetch failure -> broker_evidence == {} + last_evidence_fetch_error (distinct from verified empty)
    st_first_err = reconcile_assignment_reserves(
        None, {"e_usd": facts["e_usd"]}, account="lx", binding="futu:REAL:1001",
        now_ms=1_797_900_000_000,
        broker_evidence_by_event_id={"e_usd": {"read_only": True, "fetch_status": "error", "errors": ["TimeoutError"], "cash_flows": [], "cash_flow_count": 0}},
        persist=True,
    )
    assert st_first_err["records"]["e_usd"]["broker_evidence"] == {}
    assert st_first_err["records"]["e_usd"]["last_evidence_fetch_error"] == ["TimeoutError"]

    # R5-10 part 2: Valid Dec 22 ord_1 flows -> ledger changes to Dec 23 ord_2 + timeout -> old Dec 22 flows MUST NOT carry over!
    st_valid_d22 = reconcile_assignment_reserves(
        st_first_err, {"e_usd": facts["e_usd"]}, account="lx", binding="futu:REAL:1001",
        now_ms=1_797_900_001_000,
        broker_evidence_by_event_id={
            "e_usd": {
                "read_only": True, "fetch_status": "ok", "clearing_date": "2026-12-22", "currency": "USD",
                "evidence_scope": {"clearing_date": "2026-12-22", "currency": "USD", "order_id": "ord_1"},
                "cash_flow_count": 1, "cash_flows": [{"cashflow_id": "cf_d22", "order_id": "ord_1"}], "errors": [],
            }
        },
        persist=True,
    )
    assert st_valid_d22["records"]["e_usd"]["broker_evidence"]["cash_flow_count"] == 1

    ev_usd_d23 = _assignment_event(
        event_id="e_usd", symbol="US.AAPL", currency="USD", strike=100.0,
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "clearing_date": "2026-12-23", "order_id": "ord_new"},
    )
    facts_d23 = extract_short_put_assignment_facts([ev_usd_d23], account="lx", binding="futu:REAL:1001")
    st_after_change_err = reconcile_assignment_reserves(
        st_valid_d22, {"e_usd": facts_d23["e_usd"]}, account="lx", binding="futu:REAL:1001",
        now_ms=1_797_900_002_000,
        broker_evidence_by_event_id={"e_usd": {"read_only": True, "fetch_status": "error", "errors": ["TimeoutError"]}},
        persist=True,
    )
    assert st_after_change_err["records"]["e_usd"]["broker_evidence"] == {}

    # R5-11: Identical cash flows returned in reversed order [cf1, cf2] vs [cf2, cf1] -> SAME evidence_fingerprint & state_version!
    cf1 = {"cashflow_id": "cf_1", "amount": -5000.0, "currency": "USD"}
    cf2 = {"cashflow_id": "cf_2", "amount": -5000.0, "currency": "USD"}
    st_ord1 = reconcile_assignment_reserves(
        None, {"e_usd": facts["e_usd"]}, account="lx", binding="futu:REAL:1001", now_ms=1_797_900_000_000,
        broker_evidence_by_event_id={"e_usd": {"read_only": True, "fetch_status": "ok", "cash_flow_count": 2, "cash_flows": [cf1, cf2], "errors": []}},
        persist=True,
    )
    st_ord2 = reconcile_assignment_reserves(
        st_ord1, {"e_usd": facts["e_usd"]}, account="lx", binding="futu:REAL:1001", now_ms=1_797_900_001_000,
        broker_evidence_by_event_id={"e_usd": {"read_only": True, "fetch_status": "ok", "cash_flow_count": 2, "cash_flows": [cf2, cf1], "errors": []}},
        persist=True,
    )
    assert st_ord2["records"]["e_usd"]["evidence_fingerprint"] == st_ord1["records"]["e_usd"]["evidence_fingerprint"]
    assert st_ord2["records"]["e_usd"]["state_version"] == st_ord1["records"]["e_usd"]["state_version"]


def test_r5_12_13_14_obsolete_failed_delivery_superseded_weekly_throttle_and_partial_fee_copy(tmp_path: Path):
    """R5-12/13/14: Obsolete failed delivery superseded when trigger confirmed; weekly throttled by evidence_changed; partial fee rendered accurately."""
    binding = "futu:REAL:1001"
    t0 = 1_797_900_000_000
    ev_a = _assignment_event(event_id="e_a", strike=100.0, event_time_ms=t0)
    ev_b = _assignment_event(event_id="e_b", strike=150.0, event_time_ms=t0 + 100)

    # R5-12: A sent -> B added, send fails -> B confirmed during backoff -> after backoff, ZERO resend!
    sent_a: list[dict[str, Any]] = []
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_a],
        send_fn=lambda **kw: sent_a.append(kw) or {"outcome": "sent", "message_id": "m_a"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0, retry_backoff_ms=60_000,
    )
    assert len(sent_a) == 1
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_a, ev_b],
        send_fn=lambda **_: {"outcome": "failed", "error": "temp"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + 1000, retry_backoff_ms=60_000,
    )
    prev_b = create_action_preview(
        account="lx", binding=binding, action="confirm", event_ids=["e_b"],
        channel="feishu", sender_id="ou_admin", conversation_id="c1",
        runtime_root=tmp_path, now_ms=t0 + 2000,
    )
    execute_action_preview(
        preview_id=prev_b["preview_id"], actor="ou_admin", channel="feishu",
        sender_id="ou_admin", conversation_id="c1", operation_id="op-conf-b",
        runtime_root=tmp_path, now_ms=t0 + 2100,
    )
    res_after_b = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_a, ev_b],
        send_fn=lambda **_: (_ for _ in ()).throw(AssertionError("obsolete failed delivery must not resend")),
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + 65_000, retry_backoff_ms=60_000,
    )
    assert res_after_b["delivery_results"] == []

    # R5-13: Overdue event receives evidence_changed 1s before 7d mark -> weekly_summary throttled for full 7 days!
    root_w = tmp_path / "weekly"
    root_w.mkdir()
    ev_old = _assignment_event(
        event_id="e_w", strike=100.0, event_time_ms=t0,
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "clearing_date": "2026-12-01"},
    )
    w_sent: list[str] = []
    # t_init (initial)
    t_init = 1_796_200_000_000
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_old],
        send_fn=lambda **kw: w_sent.append(kw["trigger_kind"]) or {"outcome": "sent", "message_id": f"mw_{len(w_sent)}"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root_w, now_ms=t_init,
    )
    # t_overdue = t_init + 1000 (overdue_once)
    t_overdue = t_init + 1000
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_old],
        send_fn=lambda **kw: w_sent.append(kw["trigger_kind"]) or {"outcome": "sent", "message_id": f"mw_{len(w_sent)}"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root_w, now_ms=t_overdue,
    )
    # 1 second before 7 days: evidence_changed!
    seven_days_ms = 7 * 24 * 3600 * 1000
    t_ev_chg = t_overdue + seven_days_ms - 1000
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_old],
        broker_evidence_by_event_id={"e_w": {"read_only": True, "fetch_status": "ok", "cash_flow_count": 1, "cash_flows": [{"id": "c1"}], "errors": []}},
        send_fn=lambda **kw: w_sent.append(kw["trigger_kind"]) or {"outcome": "sent", "message_id": f"mw_{len(w_sent)}"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root_w, now_ms=t_ev_chg,
    )
    # 1 second later: MUST NOT send weekly_summary because evidence_changed was sent 1 second ago!
    r_throttled = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_old],
        send_fn=lambda **kw: w_sent.append(kw["trigger_kind"]) or {"outcome": "sent", "message_id": f"mw_{len(w_sent)}"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root_w, now_ms=t_overdue + seven_days_ms + 1000,
    )
    assert w_sent == ["initial", "overdue_once", "evidence_changed"]
    assert r_throttled["delivery_results"] == []

    # R5-14: Principal 10000 + known option fee 2.50 + unknown stock fee -> card renders partial known fee accurately!
    root_f = tmp_path / "partial_fee"
    root_f.mkdir()
    ev_pf = _assignment_event(
        event_id="e_pf", strike=100.0, contracts=1, option_fee=2.50, option_fee_basis="actual",
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "clearing_date": "2026-12-22"},
    )
    rendered_cards: list[dict[str, Any]] = []
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_pf],
        send_fn=lambda **kw: rendered_cards.append(kw["card_content"]) or {"outcome": "sent", "message_id": "m_pf"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root_f, now_ms=t0,
    )
    md = rendered_cards[0]["elements"][0]["content"]
    assert "10002.500000" in md
    assert "含部分已知费用" in md
    assert "暂仅预留本金" not in md


# ---------------------------------------------------------------------------
# Regression Suite for Code Review R6 Findings (R6-01 .. R6-14)
# ---------------------------------------------------------------------------


def test_r6_01_13_voided_open_ignored_and_same_leg_conflicting_account_detected():
    """R6-01 & R6-13: Voided open event never overrides valid open lot; conflicting same-leg futu_account_id triggers conflict."""
    from src.application.ledger.event_codec import encode_trade_event_for_storage, trade_event_application_payload

    ck = ContractKey.from_values(
        broker="futu", account="lx", underlying_symbol="US.AAPL",
        option_type="put", strike=100.0, expiration_ymd="2026-12-19",
    )
    op_good = TradeEvent(
        event_id="op_good", event_type="open", event_time_ms=1_797_600_000_000,
        contract_key=ck, contracts=1, price=2.0, currency="USD", source="futu",
        multiplier=100, lot_id="lot_r601",
        raw_payload={"futu_account_id": "1001", "trd_env": "REAL", "fields": {"side": "short", "multiplier": 100}},
    )
    op_bad = TradeEvent(
        event_id="op_bad_9999", event_type="open", event_time_ms=1_797_600_100_000,
        contract_key=ck, contracts=1, price=2.0, currency="USD", source="futu",
        multiplier=100, lot_id="lot_r601",
        raw_payload={"futu_account_id": "9999", "trd_env": "REAL", "fields": {"side": "short", "multiplier": 100}},
    )
    void_bad = TradeEvent(
        event_id="void_op_bad", event_type="void", event_time_ms=1_797_600_200_000,
        contract_key=ck, contracts=1, price=0.0, currency="USD", source="futu",
        multiplier=100, target_event_id="op_bad_9999",
        raw_payload={"target_event_id": "op_bad_9999"},
    )
    asgn = TradeEvent(
        event_id="asgn_r601", event_type="assignment", event_time_ms=1_797_700_000_000,
        contract_key=ck, contracts=1, price=0.0, currency="USD", source="futu",
        multiplier=100, lot_id="lot_r601", target_lot_id="lot_r601",
        raw_payload={"fields": {"side": "short", "multiplier": 100}},
    )
    decoded = [
        trade_event_application_payload(json.loads(encode_trade_event_for_storage(e).event_json))
        for e in (op_good, op_bad, void_bad, asgn)
    ]
    facts = extract_short_put_assignment_facts(decoded, account="lx", binding="futu:REAL:1001")
    summary = assignment_reserve_summary(
        reconcile_assignment_reserves(
            None, facts, account="lx", binding="futu:REAL:1001", now_ms=1_797_900_000_000, persist=False,
        )
    )
    assert summary["reserved_by_currency"] == {"USD": 10_000.0}

    # R6-13: Same open leg with raw_payload.futu_account_id='1001' AND conflicting top-level '9999' -> conflict!
    op_alias_conflict = json.loads(encode_trade_event_for_storage(op_good).event_json)
    op_alias_conflict["futu_account_id"] = "9999"
    decoded_c = [
        trade_event_application_payload(op_alias_conflict),
        trade_event_application_payload(json.loads(encode_trade_event_for_storage(asgn).event_json)),
    ]
    facts_c = extract_short_put_assignment_facts(decoded_c, account="lx", binding="futu:REAL:1001")
    summary_c = assignment_reserve_summary(
        reconcile_assignment_reserves(
            None, facts_c, account="lx", binding="futu:REAL:1001", now_ms=1_797_900_000_000, persist=False,
        )
    )
    assert "asgn_r601" in summary_c["conflict_event_ids"]
    assert "USD" in summary_c["blocked_currencies"]


def test_r6_02_03_currency_migration_blocks_old_card_and_isolates_new_currency(
    tmp_path: Path, monkeypatch
):
    """R6-02 & R6-03: Migrating USD->HKD removes actions from old USD card & blocks cross-currency callback; post-confirm USD->HKD blocks BOTH USD and HKD."""
    from src.application.bot.control.operation_policy import InboundOperationPolicy

    binding = "futu:REAL:1001"
    t0 = 1_797_900_000_000
    ev_usd = _assignment_event(event_id="e_ccy", symbol="US.AAPL", currency="USD", strike=100.0, contracts=1, event_time_ms=t0)
    patched_cards: list[dict[str, Any]] = []
    sent_cards: list[dict[str, Any]] = []

    r1 = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_usd],
        send_fn=lambda **kw: sent_cards.append(kw) or {"outcome": "sent", "message_id": f"m_{len(sent_cards)}"},
        patch_fn=lambda **kw: patched_cards.append(kw) or {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0,
    )
    old_usd_card_id = r1["delivery_results"][0]["card_id"]

    # Record currency corrected USD -> HKD
    ev_hkd = _assignment_event(
        event_id="e_ccy", symbol="HK.00700", currency="HKD", strike=100.0, contracts=1, multiplier=100, event_time_ms=t0,
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "HKD", "clearing_date": "2026-12-22"},
    )
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_hkd],
        send_fn=lambda **kw: sent_cards.append(kw) or {"outcome": "sent", "message_id": f"m_{len(sent_cards)}"},
        patch_fn=lambda **kw: patched_cards.append(kw) or {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + 1000,
    )
    # Old USD card was PATCHed to terminal/migrated with NO action buttons!
    assert len(patched_cards) == 1
    assert not any(el.get("tag") == "action" for el in patched_cards[0]["content"]["elements"])
    with assignment_tx(assignment_db_path(tmp_path), persist=False) as conn:
        rec = read_assignment_state(conn, "lx")["records"]["e_ccy"]
        old_v = conn.execute("SELECT card_version, card_state FROM assignment_notification_cards WHERE card_id = ?", (old_usd_card_id,)).fetchone()
    assert old_v["card_state"] == "completed"

    # Even if forced active, clicking old USD card for HKD record MUST fail with currency/not_active mismatch!
    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-r602-hmac-key-0123456789abcdef")
    admin_policy = InboundOperationPolicy(
        operations_enabled=True, trade_write_enabled=True, symbol_write_enabled=False,
        upgrade_write_enabled=False, model_write_enabled=False, monitor_run_enabled=False,
        admin_senders=("feishu:ou_admin",),
    )
    with pytest.raises(ValueError, match="assignment_card_not_active|assignment_card_currency_mismatch"):
        handle_assignment_card_callback(
            callback_value={
                "card_id": old_usd_card_id, "card_version": old_v["card_version"], "action": "confirm",
                "event_ids": ["e_ccy"],
                "expected_versions": {"e_ccy": rec["state_version"]},
                "expected_evidence_fingerprints": {"e_ccy": rec["evidence_fingerprint"]},
            },
            sender_id="ou_admin", allowed_senders="ou_admin", operation_id="op-cross-ccy",
            operation_policy=admin_policy, expected_binding=binding, ledger_trade_events=[ev_hkd],
            runtime_root=tmp_path, now_ms=t0 + 2000,
        )

    # R6-03: Confirmed USD assignment later corrected to HKD -> blocks BOTH USD AND HKD in summary & sell-put capacity!
    root3 = tmp_path / "r603"
    root3.mkdir()
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev_usd], runtime_root=root3, persist=True, now_ms=t0,
    )
    prev = create_action_preview(
        account="lx", binding=binding, action="confirm", event_ids=["e_ccy"],
        channel="feishu", sender_id="ou_admin", conversation_id="c1", runtime_root=root3, now_ms=t0 + 100,
    )
    execute_action_preview(
        preview_id=prev["preview_id"], actor="ou_admin", channel="feishu",
        sender_id="ou_admin", conversation_id="c1", operation_id="op-r603-conf",
        runtime_root=root3, now_ms=t0 + 200,
    )
    s_conflict = observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev_hkd], runtime_root=root3, persist=True, now_ms=t0 + 300,
    )
    assert "USD" in s_conflict["blocked_currencies"]
    assert "HKD" in s_conflict["blocked_currencies"]

    p_ctx = cash_portfolio(
        {
            "cash_by_currency": {"USD": 0.0, "HKD": 10_001.0},
            "cash_gross_by_currency": {"USD": 0.0, "HKD": 10_001.0},
            "assignment_cash_reserve": s_conflict,
            "option_ctx": {
                "context_status": "available",
                "decision_snapshot_status": "trusted",
                "cash_secured_by_symbol_by_ccy": {},
                "cash_secured_total_by_ccy": {},
                "cash_secured_unavailable_by_symbol": {},
            },
        },
        account="lx",
        account_id="1001",
    )
    cap_hk = sell_put_opening_capacity(
        symbol="HK.00700", strike=100.0, multiplier=100, currency="HKD",
        portfolio_ctx=p_ctx, exchange_rate_converter=_converter(),
    )
    assert cap_hk["put_cash_capacity_available"] is False


def test_r6_04_08_09_ownership_restoration_distinct_conflict_actions_and_initial_alert(tmp_path: Path):
    """R6-04/08/09: Ownership returning to 1001 invalidates stale dismissal preview & restores state; mixed conflicts blocked; never-carded reassignment gets initial alert."""
    binding = "futu:REAL:1001"
    t0 = 1_797_900_000_000
    ev_open_1001 = {
        "event_id": "op_r604", "event_type": "open", "account": "lx", "broker": "富途",
        "symbol": "US.AAPL", "option_type": "put", "side": "short", "strike": 100.0,
        "multiplier": 100, "contracts": 1, "currency": "USD", "lot_id": "lot_r604",
        "raw_payload": {"futu_account_id": "1001", "trd_env": "REAL", "fields": {"side": "short"}},
    }
    ev_open_9999 = {**ev_open_1001, "raw_payload": {"futu_account_id": "9999", "trd_env": "REAL", "fields": {"side": "short"}}}
    ev_open_7777 = {**ev_open_1001, "raw_payload": {"futu_account_id": "7777", "trd_env": "REAL", "fields": {"side": "short"}}}
    ev_asgn = {
        **_assignment_event(event_id="e_r604", strike=100.0, contracts=1, event_time_ms=t0),
        "lot_id": "lot_r604", "target_lot_id": "lot_r604",
    }
    ev_asgn["raw_payload"].pop("stock_settlement", None)

    # Start on 1001 -> reassign to 9999 (never carded before!)
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev_open_1001, ev_asgn],
        runtime_root=tmp_path, persist=True, now_ms=t0,
    )
    # R6-09: Never-carded ownership_reassigned MUST produce an initial notification with distinct button text & exact reason!
    sent_cards: list[dict[str, Any]] = []
    r_alert = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_open_9999, ev_asgn],
        send_fn=lambda **kw: sent_cards.append(kw["card_content"]) or {"outcome": "sent", "message_id": "m_r609"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + 1000,
    )
    assert len(r_alert["delivery_results"]) == 1
    assert len(sent_cards) == 1
    assert "foreign_physical_account:9999" in sent_cards[0]["elements"][0]["content"]
    assert "确认已转外户并解除本户预留" in json.dumps(sent_cards[0], ensure_ascii=False)

    # Create dismissal preview for 9999
    prev_9999 = create_action_preview(
        account="lx", binding=binding, action="recover_to_pending", event_ids=["e_r604"],
        channel="feishu", sender_id="ou_admin", conversation_id="c1",
        runtime_root=tmp_path, now_ms=t0 + 2000,
    )
    # R6-04 part 1: Reassignment reason changes 9999 -> 7777 without sync -> stale preview REJECTED!
    with pytest.raises(ValueError, match="ownership_reason_changed"):
        execute_action_preview(
            preview_id=prev_9999["preview_id"], actor="ou_admin", channel="feishu",
            sender_id="ou_admin", conversation_id="c1", operation_id="op-r604-7777",
            expected_binding=binding, ledger_trade_events=[ev_open_7777, ev_asgn],
            require_live_verification=True, runtime_root=tmp_path, now_ms=t0 + 2100,
        )
    # R6-04 part 2: Ownership returns to 1001 (with fee +2.50) -> sync restores pending & bumps state_version, invalidating old preview!
    ev_asgn_fee = {
        **_assignment_event(event_id="e_r604", strike=100.0, contracts=1, option_fee=2.50, option_fee_basis="actual", event_time_ms=t0),
        "lot_id": "lot_r604", "target_lot_id": "lot_r604",
    }
    ev_asgn_fee["raw_payload"].pop("stock_settlement", None)
    s_restored = observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev_open_1001, ev_asgn_fee],
        runtime_root=tmp_path, persist=True, now_ms=t0 + 3000,
    )
    assert s_restored["conflict_event_ids"] == []
    assert s_restored["pending_event_ids"] == ["e_r604"]
    assert s_restored["reserved_by_currency"] == {"USD": 10_002.5}
    with pytest.raises(ValueError):
        execute_action_preview(
            preview_id=prev_9999["preview_id"], actor="ou_admin", channel="feishu",
            sender_id="ou_admin", conversation_id="c1", operation_id="op-r604-stale-after-restore",
            expected_binding=binding, ledger_trade_events=[ev_open_1001, ev_asgn_fee],
            require_live_verification=True, runtime_root=tmp_path, now_ms=t0 + 3100,
        )


def test_r6_05_07_continuous_inbox_drift_fails_closed_and_lots_generation_caught(
    tmp_path: Path, monkeypatch
):
    """R6-05 & R6-07: Exhausted seqlock retries fail closed (trusted=False); direct position_lots mutation invalidates fast path."""
    import sqlite3
    import pandas as pd
    from src.application import assignment_cash_reserve_bridge as bridge
    from src.application.ledger import assignment_snapshot as snap_mod
    from src.application.sell_put_cash import enrich_sell_put_candidates_with_cash

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r605", strike=100.0, contracts=1,
    )
    cfg = {
        "_resolved": {"market": "us"},
        "portfolio": {"source": "futu", "data_config": str(data_cfg)},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    base_ctx = cash_portfolio(
        {"cash_by_currency": {"USD": 25_000.0}, "cash_gross_by_currency": {"USD": 25_000.0}},
        account="lx",
        account_id="1001",
    )
    base_ctx.pop("assignment_cash_reserve", None)
    attached = bridge.attach_futu_assignment_cash_reserve(
        context=deepcopy(base_ctx), account="lx", cfg=cfg, base=tmp_path,
        runtime_root=tmp_path, data_config=data_cfg, persist=False,
    )
    attached["option_ctx"] = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "decision_state_fingerprint": attached["assignment_cash_reserve"]["ledger_watermark"]["decision_state_fingerprint"],
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_total_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {},
    }

    # R6-07: Mutate position_lots directly (real trigger increments position_projection_heads.lots_generation) -> MUST fail closed!
    with sqlite3.connect(db_path) as conn:
        conn.create_function("om_trade_attribution_writer_v1", 0, lambda: 1)
        conn.execute(
            "INSERT INTO position_lots (lot_id, account, fields_json, source_event_id, strike, multiplier, updated_at_ms) "
            "VALUES ('orphan_lot', 'lx', '{\"account\":\"lx\",\"status\":\"open\"}', 'e_orphan', 100.0, 100, 1)"
        )
        conn.commit()
    df = pd.DataFrame([{"strike": 100.0, "multiplier": 100, "currency": "USD"}])
    out_corrupt = enrich_sell_put_candidates_with_cash(
        df_labeled=df, symbol="US.AAPL", portfolio_ctx=attached,
        exchange_rate_converter=_converter(), runtime_root=tmp_path,
    )
    assert out_corrupt.iloc[0]["cash_secured_unavailable_reason"] == "cash_position_snapshot_mismatch"
    assert int(out_corrupt.iloc[0]["max_new_contracts"]) == 0

    # R6-05: Continuous inbox token change across all seqlock attempts -> trusted=False!
    counter = [0]

    def _always_changing_token(*_a, **_k):
        counter[0] += 1
        return f"tok_{counter[0]}"

    monkeypatch.setattr(snap_mod, "_read_trade_source_inbox_state_fingerprint_readonly", _always_changing_token)
    coherent_unstable = snap_mod.read_coherent_ledger_assignment_snapshot(
        db_path, account="lx", use_writer_lock=False,
    )
    assert coherent_unstable["trusted"] is False
    assert coherent_unstable["snapshot_status"] == "source_unstable"


def test_r6_06_10_superseded_failed_reclaimed_and_full_idempotency_key_comparison(tmp_path: Path):
    """R6-06 & R6-10: A(failed)->A+B(failed)->A reclaims superseded failed row after backoff; added overdue trigger re-plans instead of reusing stale trigger_event_ids."""
    binding = "futu:REAL:1001"
    t0 = 1_797_900_000_000
    ev_a = _assignment_event(event_id="e_a6", strike=100.0, event_time_ms=t0)
    ev_b = _assignment_event(event_id="e_b6", strike=150.0, event_time_ms=t0 + 100)
    ev_void_b = {"event_id": "void_b6", "event_type": "void", "target_event_id": "e_b6"}

    # R6-06: A fails -> A+B fails (supersedes A) -> B voided -> after backoff, A reclaims and sends!
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_a],
        send_fn=lambda **_: {"outcome": "failed", "error": "net_down"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0, retry_backoff_ms=60_000,
    )
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_a, ev_b],
        send_fn=lambda **_: {"outcome": "failed", "error": "net_down"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + 1000, retry_backoff_ms=60_000,
    )
    sent_after: list[dict[str, Any]] = []
    r_recover = run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_a, ev_b, ev_void_b],
        send_fn=lambda **kw: sent_after.append(kw) or {"outcome": "sent", "message_id": "m_a6_ok"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=tmp_path, now_ms=t0 + 65_000, retry_backoff_ms=60_000,
    )
    assert len(sent_after) == 1
    assert r_recover["delivery_results"][0]["outcome"] == "sent"

    # R6-10: A & B already notified; day 1 A overdue fails -> day 2 BOTH A & B overdue -> retry MUST cover both A & B in one send!
    root2 = tmp_path / "r610"
    root2.mkdir()
    ev_o1 = _assignment_event(
        event_id="e_o1", strike=100.0, event_time_ms=1_796_000_000_000,
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "clearing_date": "2026-12-10"},
    )
    ev_o2 = _assignment_event(
        event_id="e_o2", strike=120.0, event_time_ms=1_796_000_001_000,
        stock_settlement={"side": "buy", "shares": 100, "price": 120.0, "currency": "USD", "clearing_date": "2026-12-11"},
    )
    # Initial send on Dec 10 (neither overdue yet)
    t_dec10 = int(datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc).timestamp() * 1000)
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_o1, ev_o2],
        send_fn=lambda **_: {"outcome": "sent", "message_id": "m_init_10"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root2, now_ms=t_dec10, retry_backoff_ms=60_000,
    )
    # Dec 11: only e_o1 is overdue -> fails!
    t_dec11 = int(datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc).timestamp() * 1000)
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_o1, ev_o2],
        send_fn=lambda **_: {"outcome": "failed", "error": "temp"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root2, now_ms=t_dec11, retry_backoff_ms=60_000,
    )
    # Dec 12: BOTH e_o1 & e_o2 overdue -> sends ONE combined overdue covering both, then 1s later sends 0!
    t_dec12 = int(datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc).timestamp() * 1000)
    overdue_sends: list[str] = []
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_o1, ev_o2],
        send_fn=lambda **kw: overdue_sends.append(kw["trigger_kind"]) or {"outcome": "sent", "message_id": "m_ov_both"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root2, now_ms=t_dec12, retry_backoff_ms=60_000,
    )
    run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_o1, ev_o2],
        send_fn=lambda **kw: overdue_sends.append(kw["trigger_kind"]) or {"outcome": "sent", "message_id": "m_dup"},
        patch_fn=lambda **_: {"outcome": "sent"},
        runtime_root=root2, now_ms=t_dec12 + 1000, retry_backoff_ms=60_000,
    )
    assert overdue_sends == ["overdue_once"]


def test_r6_11_12_14_unattributed_diagnostic_isolated_stale_evidence_ignored_and_legacy_order_checked():
    """R6-11/12/14: Unattributed missing-currency diagnostic never changes evidence_fingerprint; stale earlier evidence never overwrites newer; legacy scope checks order_id."""
    from src.application.assignment_cash_notification import _build_per_event_broker_evidence

    ev_u = _assignment_event(
        event_id="e_u11", symbol="US.AAPL", currency="USD", strike=100.0,
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "clearing_date": "2026-12-22", "order_id": "x1"},
    )
    facts = extract_short_put_assignment_facts([ev_u], account="lx", binding="futu:REAL:1001")

    # R6-11: Unrelated missing-currency row for order x3 MUST NOT change evidence_fingerprint or state_version!
    class EmptyGW:
        def get_cash_flows(self, **_k):
            return []

    class NoCcyOtherOrderGW:
        def get_cash_flows(self, **_k):
            return [{"cashflow_id": "cf_x3", "order_id": "x3", "acc_id": "1001", "trd_env": "REAL", "clearing_date": "2026-12-22"}]

    e1 = _build_per_event_broker_evidence(facts, gateway=EmptyGW(), account_id="1001", environment="REAL", observed_at_ms=1000)
    e2 = _build_per_event_broker_evidence(facts, gateway=NoCcyOtherOrderGW(), account_id="1001", environment="REAL", observed_at_ms=2000)
    s1 = reconcile_assignment_reserves(None, facts, account="lx", binding="futu:REAL:1001", now_ms=1000, broker_evidence_by_event_id=e1, persist=True)
    s2 = reconcile_assignment_reserves(s1, facts, account="lx", binding="futu:REAL:1001", now_ms=2000, broker_evidence_by_event_id=e2, persist=True)
    assert s2["records"]["e_u11"]["evidence_fingerprint"] == s1["records"]["e_u11"]["evidence_fingerprint"]
    assert s2["records"]["e_u11"]["state_version"] == s1["records"]["e_u11"]["state_version"]

    # R6-12: Newer evidence (t=60_000, 1 flow) already committed -> late earlier evidence (t=10_000, empty) MUST NOT overwrite!
    s_newer = reconcile_assignment_reserves(
        s1, facts, account="lx", binding="futu:REAL:1001", now_ms=60_000,
        broker_evidence_by_event_id={
            "e_u11": {
                "read_only": True, "fetch_status": "ok", "clearing_date": "2026-12-22", "currency": "USD",
                "evidence_scope": {"clearing_date": "2026-12-22", "currency": "USD", "order_id": "x1"},
                "evidence_observed_at_ms": 60_000, "cash_flow_count": 1,
                "cash_flows": [{"cashflow_id": "cf_real", "order_id": "x1", "currency": "USD"}], "errors": [],
            }
        },
        persist=True,
    )
    assert s_newer["records"]["e_u11"]["broker_evidence"]["cash_flow_count"] == 1
    s_late_stale = reconcile_assignment_reserves(
        s_newer, facts, account="lx", binding="futu:REAL:1001", now_ms=10_000,
        broker_evidence_by_event_id={
            "e_u11": {
                "read_only": True, "fetch_status": "ok", "clearing_date": "2026-12-22", "currency": "USD",
                "evidence_scope": {"clearing_date": "2026-12-22", "currency": "USD", "order_id": "x1"},
                "evidence_observed_at_ms": 10_000, "cash_flow_count": 0, "cash_flows": [], "errors": [],
            }
        },
        persist=True,
    )
    assert s_late_stale["records"]["e_u11"]["broker_evidence"]["cash_flow_count"] == 1
    assert s_late_stale["records"]["e_u11"]["state_version"] == s_newer["records"]["e_u11"]["state_version"]

    # R6-14: Legacy evidence (without evidence_scope) holding order x1 -> same-day order change to x2 + timeout MUST NOT keep x1 flows!
    legacy_state = deepcopy(s_newer)
    legacy_state["records"]["e_u11"]["broker_evidence"].pop("evidence_scope", None)
    ev_u_x2 = _assignment_event(
        event_id="e_u11", symbol="US.AAPL", currency="USD", strike=100.0,
        stock_settlement={"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "clearing_date": "2026-12-22", "order_id": "x2"},
    )
    facts_x2 = extract_short_put_assignment_facts([ev_u_x2], account="lx", binding="futu:REAL:1001")
    s_x2_err = reconcile_assignment_reserves(
        legacy_state, facts_x2, account="lx", binding="futu:REAL:1001", now_ms=70_000,
        broker_evidence_by_event_id={"e_u11": {"read_only": True, "fetch_status": "error", "errors": ["TimeoutError"]}},
        persist=True,
    )
    assert s_x2_err["records"]["e_u11"]["broker_evidence"] == {}


def test_r7_01_read_state_sqlite_operational_error_fails_closed(tmp_path: Path, monkeypatch):
    """R7-01: OperationalError (e.g. locked table) in read_state must propagate and fail closed, never masquerade as uninitialized."""
    import sqlite3
    from contextlib import contextmanager
    from src.application import assignment_cash_reserve as reserve_mod
    from src.application import cash_headroom_query as query_mod
    from src.application.runtime_paths import user_record_discovery_scope

    # 1. Existing DB without table -> returns None (no such table is allowed).
    empty_db = tmp_path / "empty.sqlite3"
    with sqlite3.connect(empty_db) as conn:
        assert reserve_mod.read_state(conn, "lx") is None
        assert reserve_mod.read_card_row(conn, "card_x") is None

    # 2. Real locked/failing connection raising OperationalError -> MUST propagate!
    class _LockedConn:
        def execute(self, *_a, **_k):
            raise sqlite3.OperationalError("database table is locked: assignment_reserve_states")

    with pytest.raises(sqlite3.OperationalError, match="database table is locked"):
        reserve_mod.read_state(_LockedConn(), "lx")  # type: ignore[arg-type]
    with pytest.raises(sqlite3.OperationalError, match="database table is locked"):
        reserve_mod.read_card_row(_LockedConn(), "card_x")  # type: ignore[arg-type]

    # 3. End-to-end query_sell_put_cash: confirm USD 10,000, then add fee 4.75 -> post_confirm_fact_change (USD blocked).
    from src.application.ledger.api import read_coherent_ledger_assignment_snapshot

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r701", strike=100.0, contracts=1,
    )
    events = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)["trade_events"]
    binding = "futu:REAL:1001"
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=events, runtime_root=tmp_path, persist=True,
    )
    preview = create_action_preview(
        account="lx", binding=binding, action="confirm", event_ids=["e_r701"],
        channel="feishu", sender_id="ou_1", conversation_id="oc_1", runtime_root=tmp_path,
    )
    execute_action_preview(
        preview_id=preview["preview_id"], actor="ou_1", channel="feishu",
        sender_id="ou_1", conversation_id="oc_1", operation_id="op_r701_c",
        expected_binding=binding, ledger_trade_events=events, ledger_trusted=True,
        require_live_verification=True, runtime_root=tmp_path,
    )
    # Add post-confirmation fee 4.75 via formal in-place fee update on trade_events
    with sqlite3.connect(db_path) as conn:
        conn.create_function("om_trade_attribution_writer_v1", 0, lambda: 1)
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = 'e_r701'").fetchone()
        ev_obj = json.loads(row[0])
        raw_p = ev_obj.setdefault("raw_payload", {})
        ss = raw_p.setdefault(
            "stock_settlement",
            {"side": "buy", "shares": 100, "price": 100.0, "currency": "USD", "clearing_date": "2026-12-22"},
        )
        ss["fees"] = 4.75
        ss["fee_provenance"] = {
            "basis": "actual",
            "amount": "4.75",
            "currency": "USD",
            "fee_details_sha256": "sha_r701_4.75",
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = 'e_r701'",
            (json.dumps(ev_obj),),
        )
        conn.commit()
    events_fee = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)["trade_events"]
    synced = observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=events_fee, runtime_root=tmp_path, persist=True,
    )
    assert "USD" in synced["blocked_currencies"]

    now_utc = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    portfolio = cash_portfolio(
        {"cash_by_currency": {"USD": 20_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        account_id="1001",
        evaluated_at=now_utc,
    )
    portfolio.pop("assignment_cash_reserve", None)
    monkeypatch.setattr(query_mod, "load_account_portfolio_context", lambda **_k: deepcopy(portfolio))
    monkeypatch.setattr(query_mod, "_load_option_position_records", lambda *_a, **_k: ([], {"snapshot_status": "trusted"}))
    monkeypatch.setattr(
        query_mod,
        "build_option_positions_context",
        lambda *_a, **_k: {
            "context_status": "available",
            "decision_snapshot_status": "trusted",
            "cash_secured_by_symbol_by_ccy": {"AAPL": {"USD": 8_000.0}},
            "cash_secured_total_by_ccy": {"USD": 8_000.0},
            "cash_secured_unavailable_by_symbol": {},
        },
    )

    real_tx = reserve_mod.transaction

    @contextmanager
    def _locked_tx(path, *, persist=True):
        yield _LockedConn()

    from src.application import assignment_cash_reserve_bridge as bridge_mod

    with user_record_discovery_scope(False):
        # Locked on BOTH initial read and tail check -> MUST fail closed (never USD 1,995.25!)
        monkeypatch.setattr(reserve_mod, "transaction", _locked_tx)
        monkeypatch.setattr(bridge_mod, "assignment_reserve_transaction", _locked_tx)
        res_locked = query_mod.query_sell_put_cash(
            data_config=str(data_cfg), account="lx", market="富途",
            output_format="json", base_dir=tmp_path, runtime_config={},
            no_exchange_rates=True, write_cache=False,
        )
        assert res_locked["assessment"]["status"] == "unable"
        assert res_locked["cash_free_usd"] is None
        assert res_locked["cash_occupancy_by_currency"]["USD"]["assigned_reserved"] is None
        assert res_locked["cash_occupancy_by_currency"]["USD"]["total_secured"] is None

        # Unlocked -> conflict properly surfaces and blocks USD
        monkeypatch.setattr(reserve_mod, "transaction", real_tx)
        monkeypatch.setattr(bridge_mod, "assignment_reserve_transaction", real_tx)
        res_unlocked = query_mod.query_sell_put_cash(
            data_config=str(data_cfg), account="lx", market="富途",
            output_format="json", base_dir=tmp_path, runtime_config={},
            no_exchange_rates=True, write_cache=False,
        )
        assert res_unlocked["assessment"]["status"] == "unable"
        assert res_unlocked["cash_free_usd"] is None
        assert "USD" in res_unlocked["assignment_cash_reserve"]["blocked_currencies"]

    # 4. Tail-only lock failure (initial read succeeds on clean pending reserve, tail re-check hits OperationalError) -> MUST fail closed!
    tail_dir = tmp_path / "tail_only"
    tail_dir.mkdir()
    _db_t, data_cfg_t, _repo_t = _seed_sqlite_ledger_with_assignment(
        tail_dir, account="lx", event_id="e_r701_t", strike=100.0, contracts=1,
    )
    call_n = [0]

    @contextmanager
    def _fail_second_tx(path, *, persist=True):
        call_n[0] += 1
        if call_n[0] >= 2:
            yield _LockedConn()
            return
        with real_tx(path, persist=persist) as c:
            yield c

    with user_record_discovery_scope(False):
        monkeypatch.setattr(reserve_mod, "transaction", _fail_second_tx)
        monkeypatch.setattr(bridge_mod, "assignment_reserve_transaction", _fail_second_tx)
        res_tail_locked = query_mod.query_sell_put_cash(
            data_config=str(data_cfg_t), account="lx", market="富途",
            output_format="json", base_dir=tail_dir, runtime_config={},
            no_exchange_rates=True, write_cache=False,
        )
        assert res_tail_locked["assessment"]["status"] == "unable"
        assert res_tail_locked["cash_free_usd"] is None
        assert res_tail_locked["cash_secured_unavailable_reason"] == "cash_position_snapshot_mismatch"
        monkeypatch.setattr(reserve_mod, "transaction", real_tx)
        monkeypatch.setattr(bridge_mod, "assignment_reserve_transaction", real_tx)


def test_r7_02_explicit_cross_dir_config_uses_single_runtime_root(tmp_path: Path, monkeypatch):
    """R7-02: Explicit config/data_config in dir B while base_dir is repo A uses dir B consistently; explicit OM_RUNTIME_ROOT wins."""
    from src.application import cash_headroom_query as query_mod
    from src.application.runtime_paths import user_record_discovery_scope

    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    dir_b = tmp_path / "dir_b"
    dir_b.mkdir()
    _db_b, data_cfg_b, _repo_b = _seed_sqlite_ledger_with_assignment(
        dir_b, account="lx", event_id="e_r702", strike=100.0, contracts=1, currency="HKD", symbol="HK.00700",
    )
    cfg_b = dir_b / "config.hk.json"
    cfg_b.write_text(
        json.dumps(
            {
                "portfolio": {"source": "futu", "data_config": str(data_cfg_b)},
                "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
            }
        ),
        encoding="utf-8",
    )
    now_utc = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    portfolio = cash_portfolio(
        {"cash_by_currency": {"HKD": 20_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        account_id="1001",
        evaluated_at=now_utc,
    )
    portfolio.pop("assignment_cash_reserve", None)
    monkeypatch.setattr(query_mod, "load_account_portfolio_context", lambda **_k: deepcopy(portfolio))
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)

    with user_record_discovery_scope(False):
        res_b = query_mod.query_sell_put_cash(
            config=str(cfg_b), data_config=str(data_cfg_b), account="lx",
            output_format="json", base_dir=repo_a,
            no_exchange_rates=True, write_cache=False,
        )
        assert res_b["assessment"]["status"] == "cash_headroom_only"
        assert res_b["assignment_cash_reserve"]["status"] == "available"
        assert res_b["cash_occupancy_by_currency"]["HKD"]["assigned_reserved"] == pytest.approx(10_000.0)
        assert res_b["cash_occupancy_by_currency"]["HKD"]["conservative_available"] == pytest.approx(10_000.0)

        # Explicit OM_RUNTIME_ROOT pointing to dir_c (without ledger) takes precedence over dir_b and fails closed.
        dir_c = tmp_path / "dir_c"
        dir_c.mkdir()
        monkeypatch.setenv("OM_RUNTIME_ROOT", str(dir_c))
        res_c = query_mod.query_sell_put_cash(
            config=str(cfg_b), data_config=str(data_cfg_b), account="lx",
            output_format="json", base_dir=repo_a,
            no_exchange_rates=True, write_cache=False,
        )
        assert res_c["assessment"]["status"] == "unable"


def test_r7_03_05_bot_preview_shows_proposed_fee_amount_and_dismiss_reply_uses_receipt_action(
    tmp_path: Path, monkeypatch
):
    """R7-03 & R7-05: post_confirm_fact_change preview shows proposed fee-adjusted amount; ownership_reassigned reply reports dismiss_reassigned."""
    from src.application.bot.control import assignment_reserve_operations as ops_mod
    from src.application.bot.control.command_parser import parse_bot_control_command
    from src.application.bot.control.contracts import BotInboundRequest
    from src.application.bot.control.inbound_control import execute_explicit_control
    from src.application.bot.control.operation_store import InboundOperationStore

    binding = "futu:REAL:1001"
    monkeypatch.setenv("OM_INBOUND_OPERATIONS_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_TRADE_WRITE_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_ADMIN_OPEN_IDS", "feishu:ou_admin")
    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-r7-hmac-secret-0123456789abcdef")

    # Case A (R7-03): post_confirm_fact_change preview shows BOTH old 10000 and proposed 10004.75
    ev1 = _assignment_event(event_id="e_r703", strike=100.0, contracts=1)
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev1], runtime_root=tmp_path, persist=True,
    )
    prev_c = create_action_preview(
        account="lx", binding=binding, action="confirm", event_ids=["e_r703"],
        channel="feishu", sender_id="ou_admin", conversation_id="chat-r7", runtime_root=tmp_path,
    )
    execute_action_preview(
        preview_id=prev_c["preview_id"], actor="ou_admin", channel="feishu",
        sender_id="ou_admin", conversation_id="chat-r7", operation_id="op_c703",
        expected_binding=binding, ledger_trade_events=[ev1], ledger_trusted=True,
        require_live_verification=True, runtime_root=tmp_path,
    )
    ev1_fee = _assignment_event(
        event_id="e_r703",
        strike=100.0,
        contracts=1,
        stock_settlement={
            "side": "buy",
            "shares": 100,
            "price": 100.0,
            "currency": "USD",
            "clearing_date": "2026-12-22",
            "fees": 4.75,
            "fee_provenance": {
                "basis": "actual",
                "amount": "4.75",
                "currency": "USD",
                "fee_details_sha256": "sha_r703_4.75",
            },
        },
    )
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev1_fee], runtime_root=tmp_path, persist=True,
    )

    store = InboundOperationStore(tmp_path / "ops.sqlite3")
    monkeypatch.setattr(
        ops_mod,
        "load_live_assignment_write_context",
        lambda **_k: (binding, [ev1_fee], True, tmp_path),
    )

    def _req(text: str) -> BotInboundRequest:
        return BotInboundRequest(
            channel="feishu",
            sender_id="ou_admin",
            conversation_id="chat-r7",
            text=text,
            config_key="us",
            reply_context={"runtime_root": str(tmp_path)},
        )

    prev_cmd = parse_bot_control_command("/assignment-reserve lx preview-recover e_r703")
    assert prev_cmd is not None
    prev_resp = execute_explicit_control(
        prev_cmd, request=_req("/assignment-reserve lx preview-recover e_r703"),
        command_id="in_r703_p", operation_store=store,
    )
    assert prev_resp.ok is True
    target = prev_resp.result["data"]["preview"]["targets"][0]
    assert target["reserved_amount"] == "10000.000000"
    assert target["proposed_reserved_amount"] == "10004.750000"
    assert target["proposed_known_fee"] == "4.750000"
    assert target["proposed_currency"] == "USD"
    assert "10004.750000" in prev_resp.response_text
    assert "4.750000" in prev_resp.response_text
    assert "拟恢复" in prev_resp.response_text

    conf_cmd = parse_bot_control_command("/confirm assignment-reserve in_r703_p")
    assert conf_cmd is not None
    conf_resp = execute_explicit_control(
        conf_cmd, request=_req("/confirm assignment-reserve in_r703_p"),
        command_id="in_r703_c", operation_store=store,
    )
    assert conf_resp.ok is True
    assert "recover_to_pending" in conf_resp.response_text

    # Case B (R7-05): ownership_reassigned confirmation reply MUST report dismiss_reassigned, NOT recover_to_pending!
    ev2 = _assignment_event(event_id="e_r705", strike=100.0, contracts=1)
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev2], runtime_root=tmp_path, persist=True,
    )
    ev2_other = deepcopy(ev2)
    ev2_other["futu_account_id"] = "9999"
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=[ev2_other], runtime_root=tmp_path, persist=True,
    )
    monkeypatch.setattr(
        ops_mod,
        "load_live_assignment_write_context",
        lambda **_k: (binding, [ev2_other], True, tmp_path),
    )
    prev_d_cmd = parse_bot_control_command("/assignment-reserve lx preview-recover e_r705")
    assert prev_d_cmd is not None
    prev_d = execute_explicit_control(
        prev_d_cmd, request=_req("/assignment-reserve lx preview-recover e_r705"),
        command_id="in_r705_p", operation_store=store,
    )
    assert prev_d.ok is True
    assert "解除本户预留" in prev_d.response_text
    conf_d_cmd = parse_bot_control_command("/confirm assignment-reserve in_r705_p")
    assert conf_d_cmd is not None
    conf_d = execute_explicit_control(
        conf_d_cmd, request=_req("/confirm assignment-reserve in_r705_p"),
        command_id="in_r705_c", operation_store=store,
    )
    assert conf_d.ok is True
    assert "dismiss_reassigned" in conf_d.response_text
    assert "recover_to_pending" not in conf_d.response_text


def test_r7_04_cash_occupancy_unknown_assigned_reserve_emits_none_not_zero():
    """R7-04: assigned_usable=False must emit assigned_reserved=None and total_secured=None while keeping known confirmed/pending_cap."""
    from domain.domain.cash_occupancy import project_cash_occupancy

    opt_ctx = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "cash_secured_by_symbol_by_ccy": {"AAPL": {"USD": 8_000.0}},
        "cash_secured_total_by_ccy": {"USD": 8_000.0},
        "cash_secured_unavailable_by_symbol": {},
    }
    occ_unknown = project_cash_occupancy(
        account="lx",
        cash_by_currency={"USD": 20_000.0},
        option_ctx=opt_ctx,
        cash_usable=True,
        withdrawal_usable=True,
        assigned_by_currency=None,
        assigned_usable=False,
        assigned_unavailable_reason="assignment_reserve_read_unavailable:DatabaseError",
    )
    usd_u = occ_unknown.by_currency["USD"]
    assert occ_unknown.scope_status == "unavailable"
    assert usd_u["status"] == "unavailable"
    assert usd_u["confirmed"] == pytest.approx(8_000.0)
    assert usd_u["pending_reserved_cap"] == pytest.approx(0.0)
    assert usd_u["assigned_reserved"] is None
    assert usd_u["total_secured"] is None
    assert usd_u["conservative_available"] is None
    assert occ_unknown.assigned_reserved_by_currency == {}

    # Compatible non-Futu / Longbridge caller (assigned_usable=True, assigned_by_currency=None) still emits 0.0
    occ_ok = project_cash_occupancy(
        account="lb",
        cash_by_currency={"USD": 20_000.0},
        option_ctx=opt_ctx,
        cash_usable=True,
        withdrawal_usable=True,
        assigned_by_currency=None,
        assigned_usable=True,
    )
    usd_ok = occ_ok.by_currency["USD"]
    assert occ_ok.scope_status == "available"
    assert usd_ok["assigned_reserved"] == pytest.approx(0.0)
    assert usd_ok["total_secured"] == pytest.approx(8_000.0)
    assert usd_ok["conservative_available"] == pytest.approx(12_000.0)


def test_r7_06_07_text_output_shows_assigned_reserved_and_schema_splits_broker_market(
    tmp_path: Path, monkeypatch, capsys
):
    """R7-06 & R7-07: Default text output displays assigned_reserved on per-currency row; sell-put-cash schema splits --broker and --market with default=None."""
    from src.application import cash_headroom_query as query_mod
    from src.application.runtime_paths import user_record_discovery_scope
    from src.interfaces.cli import schema_registry

    # R7-06: Text output reconciles HKD 20,000 - 0 - 0 - 10,000 (assigned) = 10,000
    _db, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r706", strike=100.0, contracts=1, currency="HKD", symbol="HK.00700",
    )
    now_utc = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    portfolio = cash_portfolio(
        {"cash_by_currency": {"HKD": 20_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        account_id="1001",
        evaluated_at=now_utc,
    )
    portfolio.pop("assignment_cash_reserve", None)
    monkeypatch.setattr(query_mod, "load_account_portfolio_context", lambda **_k: deepcopy(portfolio))
    with user_record_discovery_scope(False):
        query_mod.query_sell_put_cash(
            data_config=str(data_cfg), account="lx", market="富途",
            output_format="text", base_dir=tmp_path, runtime_config={},
            no_exchange_rates=True, write_cache=False,
        )
    text_out = capsys.readouterr().out
    assert "已指派占款 HK$10,000" in text_out or "已指派占款 HKD 10,000" in text_out or "已指派占款 10,000" in text_out
    assert "保守可用下限" in text_out
    assert "已指派待确认占款" in text_out

    # R7-07: sell-put-cash schema splits --broker and --market and defaults both to None
    spc = schema_registry.resolve_schema(["sell-put-cash"])
    params_by_name = {p["name"]: p for p in spc["parameters"]}
    assert params_by_name["broker"]["flags"] == ["--broker"]
    assert params_by_name["broker"].get("default") is None
    assert params_by_name["market"]["flags"] == ["--market"]
    assert params_by_name["market"].get("default") is None


def test_r8_01_config_dir_beats_external_data_config_dir_when_no_explicit_root(
    tmp_path: Path, monkeypatch
):
    """R8-01: When config B points portfolio.data_config to dir D (with valid empty ledger), query_sell_put_cash uses B's ledger and deducts B's HKD 10,000."""
    from src.application import cash_headroom_query as query_mod
    from src.application.ledger.api import open_position_ledger
    from src.application.runtime_paths import user_record_discovery_scope

    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    dir_b = tmp_path / "dir_b"
    dir_b.mkdir()
    dir_d = tmp_path / "dir_d"
    dir_d.mkdir()

    # Dir B has a real ledger with HKD 10,000 pending Short Put assignment
    _db_b, _data_cfg_b, _repo_b = _seed_sqlite_ledger_with_assignment(
        dir_b, account="lx", event_id="e_r801_b", strike=100.0, contracts=1, currency="HKD", symbol="HK.00700",
    )
    # Dir D has a separate trusted EMPTY ledger + its own data_config referenced by B/config.us.json
    data_cfg_d = dir_d / "portfolio.runtime.json"
    data_cfg_d.write_text(json.dumps({"accounts": {"lx": {"broker": "富途"}}}), encoding="utf-8")
    open_position_ledger(data_cfg_d, runtime_root=dir_d)

    cfg_b = dir_b / "config.us.json"
    cfg_b.write_text(
        json.dumps(
            {
                "portfolio": {"source": "futu", "data_config": str(data_cfg_d)},
                "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
            }
        ),
        encoding="utf-8",
    )

    now_utc = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    portfolio = cash_portfolio(
        {"cash_by_currency": {"HKD": 20_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        account_id="1001",
        evaluated_at=now_utc,
    )
    portfolio.pop("assignment_cash_reserve", None)
    monkeypatch.setattr(query_mod, "load_account_portfolio_context", lambda **_k: deepcopy(portfolio))
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)

    with user_record_discovery_scope(False):
        # Agent passes BOTH config=B/config.us.json AND data_config=D/portfolio.runtime.json -> MUST select instance B (HKD 10,000 deducted, available 10,000)!
        res_agent = query_mod.query_sell_put_cash(
            config=str(cfg_b),
            data_config=str(data_cfg_d),
            account="lx",
            output_format="json",
            base_dir=repo_a,
            no_exchange_rates=True,
            write_cache=False,
        )
        assert res_agent["assessment"]["status"] == "cash_headroom_only"
        assert res_agent["cash_occupancy_by_currency"]["HKD"]["assigned_reserved"] == pytest.approx(10_000.0)
        assert res_agent["cash_occupancy_by_currency"]["HKD"]["conservative_available"] == pytest.approx(10_000.0)

        # Explicit OM_RUNTIME_ROOT=D still overrides B -> reads D's empty ledger (available 20,000)
        monkeypatch.setenv("OM_RUNTIME_ROOT", str(dir_d))
        res_env_d = query_mod.query_sell_put_cash(
            config=str(cfg_b),
            data_config=str(data_cfg_d),
            account="lx",
            output_format="json",
            base_dir=repo_a,
            no_exchange_rates=True,
            write_cache=False,
        )
        assert res_env_d["assessment"]["status"] == "cash_headroom_only"
        assert res_env_d["cash_occupancy_by_currency"]["HKD"]["assigned_reserved"] == pytest.approx(0.0)
        assert res_env_d["cash_occupancy_by_currency"]["HKD"]["conservative_available"] == pytest.approx(20_000.0)

        # Data-config-only call (no config, no OM_RUNTIME_ROOT) still falls back to data_config parent (dir_d)
        monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
        res_data_only = query_mod.query_sell_put_cash(
            data_config=str(data_cfg_d),
            account="lx",
            market="富途",
            output_format="json",
            base_dir=repo_a,
            runtime_config={},
            no_exchange_rates=True,
            write_cache=False,
        )
        assert res_data_only["assessment"]["status"] == "cash_headroom_only"
        assert res_data_only["cash_occupancy_by_currency"]["HKD"]["assigned_reserved"] == pytest.approx(0.0)


def test_r8_02_sync_write_lock_skips_stale_card_patch_until_sync_succeeds(tmp_path: Path, monkeypatch):
    """R8-02: When observe_assignment_cash_reserves fails on write lock while reads still succeed, periodic runner must NOT PATCH stale 'all confirmed' card."""
    import sqlite3
    from contextlib import contextmanager
    from src.application import assignment_cash_reserve as reserve_mod
    from src.application import assignment_cash_notification as notif_mod

    binding = "futu:REAL:1001"
    t0 = 1_797_900_000_000
    ev = _assignment_event(event_id="e_r802", strike=100.0, contracts=1, event_time_ms=t0)
    sent: list[dict[str, Any]] = []
    patched: list[dict[str, Any]] = []

    def _send(**kw):
        sent.append(kw)
        return {"code": 0, "data": {"message_id": f"om_r802_{len(sent)}"}}

    def _patch(**kw):
        patched.append(kw)
        return {"code": 0}

    # 1. Initial send succeeds -> card active
    r1 = notif_mod.run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev],
        send_fn=_send, patch_fn=_patch, runtime_root=tmp_path, now_ms=t0 + 1000,
    )
    assert len(sent) == 1
    assert r1["reserve_summary"]["status"] == "available"

    # 2. Admin confirms via preview -> card queued as patch_pending (v2 = all confirmed)
    prev = create_action_preview(
        account="lx", binding=binding, action="confirm", event_ids=["e_r802"],
        channel="feishu", sender_id="ou_1", conversation_id="oc_1", runtime_root=tmp_path,
    )
    execute_action_preview(
        preview_id=prev["preview_id"], actor="ou_1", channel="feishu",
        sender_id="ou_1", conversation_id="oc_1", operation_id="op_r802_c",
        expected_binding=binding, ledger_trade_events=[ev], ledger_trusted=True,
        require_live_verification=True, runtime_root=tmp_path,
    )

    # 3. Formal post-confirmation fee 4.75 arrives, BUT write transaction hits OperationalError while read tx still succeeds!
    ev_fee = _assignment_event(
        event_id="e_r802", strike=100.0, contracts=1, event_time_ms=t0,
        stock_settlement={
            "side": "buy", "shares": 100, "price": 100.0, "currency": "USD",
            "clearing_date": "2026-12-22", "fees": 4.75,
            "fee_provenance": {"basis": "actual", "amount": "4.75", "currency": "USD", "fee_details_sha256": "sha_r802"},
        },
    )
    real_tx = reserve_mod.transaction

    @contextmanager
    def _write_locked_tx(path, *, persist=True):
        if persist:
            raise sqlite3.OperationalError("database is locked")
        with real_tx(path, persist=False) as c:
            yield c

    monkeypatch.setattr(reserve_mod, "transaction", _write_locked_tx)
    r_locked = notif_mod.run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_fee],
        send_fn=_send, patch_fn=_patch, runtime_root=tmp_path, now_ms=t0 + 2000,
    )
    assert r_locked["reserve_summary"]["status"] == "unavailable"
    assert r_locked["patch_results"] == []
    assert patched == []  # ZERO stale "all confirmed" PATCH sent while sync failed!

    # 4. Unlock -> next run reconciles fee into conflict AND patches/updates card directly with conflict (never stale "all confirmed")!
    monkeypatch.setattr(reserve_mod, "transaction", real_tx)
    r_ok = notif_mod.run_assignment_cash_notifications(
        account="lx", binding=binding, trade_events=[ev_fee],
        send_fn=_send, patch_fn=_patch, runtime_root=tmp_path, now_ms=t0 + 3000,
    )
    assert r_ok["reserve_summary"]["status"] == "available"
    assert "USD" in r_ok["reserve_summary"]["blocked_currencies"]
    assert len(patched) == 1
    assert "已全部确认" not in json.dumps(patched[0], ensure_ascii=False)


def test_r8_03_tail_mismatch_text_never_claims_stale_assigned_deduction(
    tmp_path: Path, monkeypatch, capsys
):
    """R8-03: When tail re-verification fails (snapshot mismatch), default text must NOT claim old USD 10,000 was deducted or emit stale double-suppression notice."""
    from src.application import assignment_cash_reserve_bridge as bridge_mod
    from src.application import cash_headroom_query as query_mod
    from src.application.ledger.api import read_coherent_ledger_assignment_snapshot
    from src.application.runtime_paths import user_record_discovery_scope

    db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r803", strike=100.0, contracts=1,
    )
    binding = "futu:REAL:1001"
    events = read_coherent_ledger_assignment_snapshot(db_path, account="lx", use_writer_lock=False)["trade_events"]
    observe_assignment_cash_reserves(
        account="lx", binding=binding, trade_events=events, runtime_root=tmp_path, persist=True,
    )
    prev = create_action_preview(
        account="lx", binding=binding, action="confirm", event_ids=["e_r803"],
        channel="feishu", sender_id="ou_1", conversation_id="oc_1", runtime_root=tmp_path,
    )

    real_verify = bridge_mod.verify_current_futu_reserves_readonly

    def _confirm_then_verify(*args, **kwargs):
        # Admin confirms the assignment reserve right before tail re-verification
        execute_action_preview(
            preview_id=prev["preview_id"], actor="ou_1", channel="feishu",
            sender_id="ou_1", conversation_id="oc_1", operation_id="op_r803_c",
            expected_binding=binding, ledger_trade_events=events, ledger_trusted=True,
            require_live_verification=True, runtime_root=tmp_path,
        )
        return real_verify(*args, **kwargs)

    now_utc = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    portfolio = cash_portfolio(
        {"cash_by_currency": {"USD": 20_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        account_id="1001",
        evaluated_at=now_utc,
    )
    portfolio.pop("assignment_cash_reserve", None)
    monkeypatch.setattr(query_mod, "load_account_portfolio_context", lambda **_k: deepcopy(portfolio))
    monkeypatch.setattr(bridge_mod, "verify_current_futu_reserves_readonly", _confirm_then_verify)

    with user_record_discovery_scope(False):
        res = query_mod.query_sell_put_cash(
            data_config=str(data_cfg), account="lx", market="富途",
            output_format="text", base_dir=tmp_path, runtime_config={},
            no_exchange_rates=True, write_cache=False,
        )
    text_out = capsys.readouterr().out
    assert res["assessment"]["status"] == "unable"
    assert res["temporary_double_suppression_notice"] is None
    assert "已在上方分币种占用行单列扣减" not in text_out
    assert "存在未人工核销的 Short Put 指派扣款预留" not in text_out


def test_r9_01_explicit_config_beats_user_runtime_root_record(tmp_path: Path, monkeypatch):
    """R9-01: Explicit config_path B must beat implicit ~/.config/options-monitor/runtime-root record D while preserving OM_RUNTIME_ROOT and command scope precedence."""
    from src.application import cash_headroom_query as query_mod
    from src.application import runtime_paths as rp_mod
    from src.application.ledger.api import open_position_ledger
    from src.application.runtime_paths import runtime_root_scope, user_record_discovery_scope

    repo_a = tmp_path / "repo_a"
    repo_a.mkdir()
    dir_b = tmp_path / "dir_b"
    dir_b.mkdir()
    dir_d = tmp_path / "dir_d"
    dir_d.mkdir()
    (dir_d / "config.yaml").write_text("version: 1\n", encoding="utf-8")

    # Dir B has HKD 10,000 pending Short Put assignment; Dir D has trusted empty ledger
    _db_b, data_cfg_b, _repo_b = _seed_sqlite_ledger_with_assignment(
        dir_b, account="lx", event_id="e_r901_b", strike=100.0, contracts=1, currency="HKD", symbol="HK.00700",
    )
    data_cfg_d = dir_d / "portfolio.runtime.json"
    data_cfg_d.write_text(json.dumps({"accounts": {"lx": {"broker": "富途"}}}), encoding="utf-8")
    open_position_ledger(data_cfg_d, runtime_root=dir_d)

    cfg_b = dir_b / "config.us.json"
    cfg_b.write_text(
        json.dumps(
            {
                "portfolio": {"source": "futu", "data_config": str(data_cfg_b)},
                "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
            }
        ),
        encoding="utf-8",
    )

    # Synthetic user runtime-root record pointing to D
    fake_home = tmp_path / "home"
    rec = fake_home / ".config" / "options-monitor" / "runtime-root"
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(f"{dir_d}\n", encoding="utf-8")
    rec.chmod(0o600)
    monkeypatch.setattr(rp_mod, "runtime_root_record_path", lambda **_k: rec)
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)

    now_utc = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    portfolio = cash_portfolio(
        {"cash_by_currency": {"HKD": 20_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        account_id="1001",
        evaluated_at=now_utc,
    )
    portfolio.pop("assignment_cash_reserve", None)
    monkeypatch.setattr(query_mod, "load_account_portfolio_context", lambda **_k: deepcopy(portfolio))

    # User record discovery ENABLED (real default): explicit config=B MUST beat user_record D -> deducts HKD 10,000!
    with user_record_discovery_scope(True):
        res_b = query_mod.query_sell_put_cash(
            config=str(cfg_b),
            data_config=str(data_cfg_b),
            account="lx",
            output_format="json",
            base_dir=repo_a,
            no_exchange_rates=True,
            write_cache=False,
        )
        assert res_b["assessment"]["status"] == "cash_headroom_only"
        assert res_b["cash_occupancy_by_currency"]["HKD"]["assigned_reserved"] == pytest.approx(10_000.0)
        assert res_b["cash_occupancy_by_currency"]["HKD"]["conservative_available"] == pytest.approx(10_000.0)

        # Without explicit config (implicit discovery): user_record D still applies!
        res_implicit = query_mod.query_sell_put_cash(
            account="lx",
            market="富途",
            output_format="json",
            base_dir=repo_a,
            runtime_config={},
            no_exchange_rates=True,
            write_cache=False,
        )
        assert res_implicit["assessment"]["status"] == "cash_headroom_only"
        assert res_implicit["cash_occupancy_by_currency"]["HKD"]["assigned_reserved"] == pytest.approx(0.0)

        # Explicit OM_RUNTIME_ROOT=D still beats explicit config=B
        monkeypatch.setenv("OM_RUNTIME_ROOT", str(dir_d))
        res_env = query_mod.query_sell_put_cash(
            config=str(cfg_b),
            data_config=str(data_cfg_b),
            account="lx",
            output_format="json",
            base_dir=repo_a,
            no_exchange_rates=True,
            write_cache=False,
        )
        assert res_env["cash_occupancy_by_currency"]["HKD"]["assigned_reserved"] == pytest.approx(0.0)
        monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)

        # Active command runtime_root_scope(D) still beats explicit config=B
        with runtime_root_scope(dir_d, source="command_scope"):
            res_scoped = query_mod.query_sell_put_cash(
                config=str(cfg_b),
                data_config=str(data_cfg_b),
                account="lx",
                output_format="json",
                base_dir=repo_a,
                no_exchange_rates=True,
                write_cache=False,
            )
            assert res_scoped["cash_occupancy_by_currency"]["HKD"]["assigned_reserved"] == pytest.approx(0.0)


def test_r9_02_no_route_write_lock_reports_unavailable_not_synced(tmp_path: Path, monkeypatch):
    """R9-02: No-Feishu-route branch in dispatch_assignment_cash_notifications_for_account must report unavailable when sync write fails, and synced_no_route once unlocked."""
    import sqlite3
    from contextlib import contextmanager
    from src.application import assignment_cash_notification as notif_mod
    from src.application import assignment_cash_reserve as reserve_mod

    _db_path, data_cfg, _repo = _seed_sqlite_ledger_with_assignment(
        tmp_path, account="lx", event_id="e_r902", strike=100.0, contracts=1,
    )
    cfg = {
        "portfolio": {"source": "futu", "data_config": str(data_cfg)},
        "account_settings": {"lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL"}}},
        "notifications": {"enabled": True, "routes": []},
    }
    real_tx = reserve_mod.transaction

    @contextmanager
    def _write_locked_tx(path, *, persist=True):
        if persist:
            raise sqlite3.OperationalError("database is locked")
        with real_tx(path, persist=False) as c:
            yield c

    monkeypatch.setattr(reserve_mod, "transaction", _write_locked_tx)
    res_locked = notif_mod.dispatch_assignment_cash_notifications_for_account(
        account="lx",
        config=cfg,
        base=tmp_path,
        runtime_root=tmp_path,
        data_config=data_cfg,
        evidence_gateway_factory=None,
    )
    assert res_locked["status"] == "unavailable"
    assert "assignment_reserve_storage_unavailable:OperationalError" in str(res_locked.get("reason") or "")
    assert res_locked["route_status"] == "no_feishu_notification_route"
    assert res_locked["delivery_results"] == []

    monkeypatch.setattr(reserve_mod, "transaction", real_tx)
    res_ok = notif_mod.dispatch_assignment_cash_notifications_for_account(
        account="lx",
        config=cfg,
        base=tmp_path,
        runtime_root=tmp_path,
        data_config=data_cfg,
        evidence_gateway_factory=None,
    )
    assert res_ok["status"] == "synced_no_route"
    assert res_ok["reason"] == "no_feishu_notification_route"
    assert res_ok["reserve_summary"]["status"] == "available"
    assert res_ok["delivery_results"] == []


def test_wu2_assignment_two_day_one_ok_one_error_existing_pending_real_adapter(tmp_path: Path) -> None:
    """WU-2: Real _FutuBrokerPortfolioAdapter + offline transport on two-day one-ok/one-error
    covering existing pending records (same financial facts): verifies persisted broker_evidence,
    evidence_fingerprint, pending state_version advance, partial_error batch summary, unchanged
    assignment reserve (zero auto-release), and zero fetch_fresh_cash_balance calls.
    """
    from src.application import assignment_cash_notification as notif_mod
    from src.application.assignment_cash_reserve import read_state, transaction
    from src.application.provider_admission import require_broker_portfolio_port
    from src.application.ledger.api import LEDGER_DB_RELATIVE_PATH, refresh_position_lot_projection
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from domain.domain.ledger import ContractKey, TradeEvent

    db_path = (tmp_path / LEDGER_DB_RELATIVE_PATH).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    repo = SQLiteOptionPositionsRepository(db_path)
    ev1_dict = _assignment_event(
        event_id="e_wu2_d1",
        symbol="US.AAPL",
        strike=100.0,
        contracts=1,
        stock_settlement={
            "side": "buy",
            "shares": 100,
            "price": 100.0,
            "currency": "USD",
            "market": "US",
            "clearing_date": "2026-12-22",
            "order_id": "ord_d1",
        },
    )
    ev2_dict = _assignment_event(
        event_id="e_wu2_d2",
        symbol="US.MSFT",
        strike=200.0,
        contracts=1,
        stock_settlement={
            "side": "buy",
            "shares": 100,
            "price": 200.0,
            "currency": "USD",
            "market": "US",
            "clearing_date": "2026-12-23",
            "order_id": "ord_d2",
        },
    )
    for ev_d in (ev1_dict, ev2_dict):
        lot_id = f"lot_{ev_d['event_id']}"
        ck = ContractKey.from_values(
            broker="futu",
            account="lx",
            underlying_symbol=ev_d["symbol"],
            option_type="put",
            strike=float(ev_d["strike"]),
            expiration_ymd="2026-12-18",
        )
        open_ev = TradeEvent(
            event_id=f"{ev_d['event_id']}_open",
            event_type="open",
            event_time_ms=1_797_600_000_000,
            contract_key=ck,
            contracts=1,
            price=2.0,
            currency="USD",
            source="test_wu2",
            multiplier=100,
            lot_id=lot_id,
            raw_payload={"fields": {"side": "short", "multiplier": 100}},
        )
        asgn_ev = TradeEvent(
            event_id=ev_d["event_id"],
            event_type="assignment",
            event_time_ms=1_797_800_000_000,
            contract_key=ck,
            contracts=1,
            price=0.0,
            fees=0.0,
            currency="USD",
            source="option_lifecycle_decision",
            multiplier=100,
            lot_id=lot_id,
            target_lot_id=lot_id,
            raw_payload={
                "fields": {"side": "short", "multiplier": 100, "currency": "USD"},
                "target_lot_id": lot_id,
                "fee_provenance": {"basis": "actual", "amount": "0.0", "source": "lifecycle.assignment"},
                "stock_settlement": dict(ev_d["raw_payload"]["stock_settlement"]),
            },
        )
        repo.upsert_trade_event(open_ev)
        repo.upsert_trade_event(asgn_ev)
    refresh_position_lot_projection(repo)

    data_cfg = tmp_path / "data_config.json"
    data_cfg.write_text(
        json.dumps({"option_positions_sqlite": str(db_path)}),
        encoding="utf-8",
    )
    cfg = {
        "_resolved": {"market": "us"},
        "accounts": ["lx"],
        "portfolio": {"source": "futu", "data_config": str(data_cfg), "base_currency": "CNY"},
        "account_settings": {
            "lx": {"type": "futu", "futu": {"account_id": "1001", "trd_env": "REAL", "host": "127.0.0.1", "port": 11111}}
        },
        "notifications": {"enabled": True, "routes": []},
    }

    # 1. Baseline sync: creates existing pending records for both events (same financial facts)
    res_base = notif_mod.dispatch_assignment_cash_notifications_for_account(
        base=tmp_path,
        config=cfg,
        account="lx",
        runtime_root=tmp_path,
        data_config=data_cfg,
        now_ms=1_797_900_000_000,
        evidence_gateway_factory=None,
    )
    assert res_base["status"] == "synced_no_route"
    assert res_base["reserve_summary"]["reserved_by_currency"] == {"USD": 30_000.0}
    with transaction(assignment_db_path(tmp_path), persist=False) as conn:
        state_before = read_state(conn, "lx")
    assert state_before is not None
    rec_d1_before = state_before["records"]["e_wu2_d1"]
    rec_d2_before = state_before["records"]["e_wu2_d2"]
    assert rec_d1_before["status"] == "pending"
    assert rec_d2_before["status"] == "pending"
    v1_d1 = int(rec_d1_before["state_version"])
    v1_d2 = int(rec_d2_before["state_version"])
    fp1_d1 = rec_d1_before["evidence_fingerprint"]

    # 2. Second sync with real _FutuBrokerPortfolioAdapter + offline transport: day1 OK, day2 TimeoutError
    balance_calls: list[dict[str, Any]] = []
    cashflow_days: list[str] = []

    class OfflineFutuTransport:
        def get_cash_flows(self, **kwargs: Any) -> list[dict[str, Any]]:
            day = str(kwargs["clearing_date"])
            cashflow_days.append(day)
            if day == "2026-12-22":
                return [
                    {
                        "acc_id": "1001",
                        "trd_env": "REAL",
                        "clearing_date": "2026-12-22",
                        "cashflow_id": "cf_wu2_d1",
                        "currency": "USD",
                        "amount": -10000.0,
                        "order_id": "ord_d1",
                    }
                ]
            raise TimeoutError("day2 offline cashflow timeout")

        def get_account_balance(self, **kwargs: Any) -> Any:
            balance_calls.append(dict(kwargs))
            raise AssertionError("assignment evidence MUST NOT refresh cash balance")

        def close(self) -> None:
            return None

    real_port = require_broker_portfolio_port(cfg, account="lx", gateway=OfflineFutuTransport())
    fresh_balance_calls: list[dict[str, Any]] = []
    orig_fresh = real_port.fetch_fresh_cash_balance

    def _forbid_fresh(*args: Any, **kwargs: Any) -> Any:
        fresh_balance_calls.append({"args": args, "kwargs": kwargs})
        return orig_fresh(*args, **kwargs)

    real_port.fetch_fresh_cash_balance = _forbid_fresh  # type: ignore[method-assign]

    res_partial = notif_mod.dispatch_assignment_cash_notifications_for_account(
        base=tmp_path,
        config=cfg,
        account="lx",
        runtime_root=tmp_path,
        data_config=data_cfg,
        now_ms=1_797_900_060_000,
        evidence_gateway_factory=lambda *_a, **_kw: real_port,
    )
    assert res_partial["status"] == "synced_no_route"
    assert res_partial["evidence_fetch_status"] == "partial_error"
    assert "TimeoutError" in str(res_partial.get("evidence_fetch_error") or "")
    assert res_partial["reserve_summary"]["reserved_by_currency"] == {"USD": 30_000.0}
    assert sorted(cashflow_days) == ["2026-12-22", "2026-12-23"]
    assert balance_calls == []
    assert fresh_balance_calls == []

    # Read back persisted state directly from SQLite
    with transaction(assignment_db_path(tmp_path), persist=False) as conn:
        state_after = read_state(conn, "lx")
    assert state_after is not None
    rec_d1_after = state_after["records"]["e_wu2_d1"]
    rec_d2_after = state_after["records"]["e_wu2_d2"]

    # Day 1 (success): pending preserved, transient health field stripped from persisted broker_evidence,
    # normalized cash_flows persisted, fingerprint changed, state_version advanced
    assert rec_d1_after["status"] == "pending"
    assert "fetch_status" not in rec_d1_after["broker_evidence"]
    assert rec_d1_after["broker_evidence"]["clearing_date"] == "2026-12-22"
    assert rec_d1_after["broker_evidence"]["cash_flow_count"] == 1
    assert rec_d1_after["broker_evidence"]["cash_flows"][0]["cashflow_id"] == "cf_wu2_d1"
    assert rec_d1_after["evidence_fingerprint"]
    assert rec_d1_after["evidence_fingerprint"] != fp1_d1
    assert int(rec_d1_after["state_version"]) == v1_d1 + 1

    # Day 2 (failure): pending preserved, zero cross-day pollution, prior state_version intact
    assert rec_d2_after["status"] == "pending"
    assert int(rec_d2_after["state_version"]) == v1_d2
    assert rec_d2_after["broker_evidence"] == {}

    # Also verify per-event status directly on real adapter: ok vs error without batch downgrade
    real_port_direct = require_broker_portfolio_port(cfg, account="lx", gateway=OfflineFutuTransport())
    facts = extract_short_put_assignment_facts([ev1_dict, ev2_dict], account="lx", binding="futu:REAL:1001")
    per_event = notif_mod._build_per_event_broker_evidence(
        facts, gateway=real_port_direct, account_id="1001", environment="REAL", observed_at_ms=1_797_900_060_000,
    )
    assert per_event["e_wu2_d1"]["fetch_status"] == "ok"
    assert per_event["e_wu2_d2"]["fetch_status"] == "error"
    assert balance_calls == []
    assert fresh_balance_calls == []
