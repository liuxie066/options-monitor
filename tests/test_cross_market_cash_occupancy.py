from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from domain.domain.cash_occupancy import (
    build_pending_cash_reservations,
    classify_cash_secured_availability,
    project_cash_occupancy,
    resolve_pending_next_check_time,
)
from domain.domain.daily_decision_brief import normalize_daily_decision_brief
from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.option_lifecycle import expiration_observation_start_ms
from src.application.trades.close_reason_evidence import build_lifecycle_timing_policy
from src.application.trades.lifecycle_reconciliation import reconcile_lifecycle_evidence
from domain.domain.portfolio_scope import portfolio_scope_id
from domain.domain.risk_capacity import allocate_wheel_put_cash_capacity, compute_sell_put_effective_cash
from domain.domain.wheel import build_wheel_event
from src.application import cash_headroom_query as headroom_query
from src.application.agent_tools.materialization import _CASH_HEADROOM_OUTPUT_CONTRACT
from src.application.bot.control.renderer import _render_cash_headroom
from src.application.daily_decision_brief_renderer import render_fixed_report
from src.application.daily_decision_brief_service import _build_funds
from src.application.ledger import api, wheel_capacity, wheel_commands
from src.application.ledger.decision_snapshot import decision_state_snapshot
from src.application.ledger.position_context import build_position_risk_context
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.wheel_capacity import (
    build_shared_cash_capacity_fact,
    revalidate_selected_wheel_put_candidate,
)
from src.application.ledger.writer import (
    bind_lifecycle_timing_policy_atomically,
    persist_trade_event_object,
    record_zero_price_option_close_atomically,
)
from src.application.scheduled_market_calendar import scheduled_market_day_status
from src.application.sell_put_cash import (
    enrich_sell_put_candidates_with_cash,
    sell_put_opening_capacity,
)
from src.application.wheel import build_wheel_read_model
from src.application.wheel.capacity import finalize_wheel_put_capacity
from src.infrastructure.exchange_rates import CurrencyConverter, ExchangeRates
from tests.cash_evidence_helpers import cash_portfolio


def _make_pending_us_labor_day_repo(
    tmp_path: Path,
    *,
    bind_timing_policy: bool = False,
    expiration_ymd: str = "2026-09-04",
    contracts: int = 2,
) -> tuple[SQLiteOptionPositionsRepository, int, str]:
    """Create a ledger with 1 pending short put ($20k) + 1 confirmed short put ($30k)."""
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    contract = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="PDD",
        option_type="put",
        strike=100,
        expiration_ymd=expiration_ymd,
    )
    start = expiration_observation_start_ms(expiration_ymd, "US")
    assert start is not None
    event_fields = {"contract_key": contract, "currency": "USD", "source": "futu", "multiplier": 100}
    persist_trade_event_object(
        repo,
        event=TradeEvent(
            event_id="open-pdd-pending",
            event_type="open",
            event_time_ms=start - 5 * 86_400_000,
            contracts=contracts,
            price=2.0,
            lot_id="lot-pdd-pending",
            raw_payload={"side": "sell"},
            **event_fields,
        ),
    )
    aapl_contract = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="AAPL",
        option_type="put",
        strike=150,
        expiration_ymd="2026-10-16",
    )
    persist_trade_event_object(
        repo,
        event=TradeEvent(
            event_id="open-aapl-confirmed",
            event_type="open",
            event_time_ms=start - 4 * 86_400_000,
            contracts=2,
            price=3.0,
            lot_id="lot-aapl-confirmed",
            raw_payload={"side": "sell"},
            contract_key=aapl_contract,
            currency="USD",
            source="futu",
            multiplier=100,
        ),
    )
    accepted = record_zero_price_option_close_atomically(
        repo,
        contract_identity={
            "account": "lx",
            "broker": "futu",
            "futu_account_id": "REAL_1",
            "symbol": "PDD",
            "option_type": "put",
            "position_side": "short",
            "strike": 100,
            "expiration_ymd": expiration_ymd,
            "currency": "USD",
            "multiplier": 100,
            "market": "US",
        },
        evidence={
            "evidence_id": "zero-pdd-1",
            "evidence_type": "option_zero_price_close",
            "source_type": "broker_deal",
            "source_event_id": "futu:lx:REAL_1:zero-pdd-1",
            "contracts": contracts,
            "price": 0,
            "event_time_ms": start - 6 * 3_600_000,
            "received_at_ms": start + 60_000,
            "side": "buy",
            "futu_account_id": "REAL_1",
        },
        base_event=TradeEvent(
            event_id="close-pdd-pending",
            event_type="close",
            event_time_ms=start - 6 * 3_600_000,
            contracts=contracts,
            price=0,
            target_lot_id="lot-pdd-pending",
            raw_payload={"side": "buy"},
            **event_fields,
        ),
    )
    assert accepted["status"] == "accepted"
    if bind_timing_policy:
        from zoneinfo import ZoneInfo

        case_id = str(accepted["case_id"])
        cutoff = int(
            datetime.fromisoformat(expiration_ymd)
            .replace(hour=16, tzinfo=ZoneInfo("America/New_York"))
            .timestamp()
            * 1000
        )
        policy = build_lifecycle_timing_policy(
            case_id=case_id,
            market="US",
            expiration_ymd=expiration_ymd,
            contract_metadata={
                "settlement_style": "physical",
                "underlying_security_type": "equity",
                "last_trade_cutoff_ms": cutoff,
                "last_trade_cutoff_source": "instrument_policy_registry",
            },
            trading_days=[
                {"date": expiration_ymd, "type": "WHOLE"},
                {"date": "2026-09-08", "type": "WHOLE"},
            ],
            calendar_source="fixture",
            calendar_observed_at_ms=cutoff,
        )
        bound = bind_lifecycle_timing_policy_atomically(
            repo,
            case_id=case_id,
            policy=policy,
            apply_changes=True,
        )
        assert bound["created"] is True
    return repo, start, str(accepted["case_id"])


def _snapshot_and_option_ctx(
    repo: SQLiteOptionPositionsRepository,
    now_utc: datetime,
    *,
    account: str | None = "lx",
) -> tuple[dict, dict]:
    now_ms = int(now_utc.timestamp() * 1000)
    snapshot = decision_state_snapshot(
        repo,
        portfolio_scope_id=portfolio_scope_id(account or "all"),
        account=account,
        source_observed_at=now_utc.isoformat(),
        current_decision_now_ms=now_ms,
    )
    assert snapshot["snapshot_status"] == "trusted"
    option_ctx = build_position_risk_context(
        [],
        broker="futu",
        account=account,
        rates={"USDCNY": 7.0, "HKDCNY": 0.9},
        decision_snapshot=snapshot,
        lifecycle_now_ms=now_ms,
        observed_at=now_utc,
    )
    return snapshot, option_ctx


# ---------------------------------------------------------------------------
# 1. Cross-market holiday & timezone windows (US -> HK, HK -> US, DST EST/EDT)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bind_timing_policy", [False, True])
def test_us_friday_expiry_labor_day_monday_hk_window_three_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bind_timing_policy: bool,
) -> None:
    """US Friday 2026-09-04 expires; Monday 2026-09-07 is US Labor Day (HK trading).

    Verifies:
    - Next check time is Tuesday 2026-09-08 11:30 EDT (never review_after_ms 5min later).
    - 100k - 30k confirmed - 20k pending = 50k conservative across headroom, brief, CSP, and Wheel.
    - No double deduction even though total_secured already contains pending_reserved_cap.
    """
    repo, start, _case_id = _make_pending_us_labor_day_repo(
        tmp_path, bind_timing_policy=bind_timing_policy
    )
    # Check 5 minutes after zero-price close too (must NOT use review_after_ms).
    if bind_timing_policy:
        early_utc = datetime.fromtimestamp((start + 5 * 60_000) / 1000.0, tz=timezone.utc)
        _, early_ctx = _snapshot_and_option_ctx(repo, early_utc)
        res_early = early_ctx["cash_secured_pending_reservations"][0]
        assert res_early["next_check_at_local"] == "2026-09-08T11:30:00-04:00"
        assert res_early["deadline_elapsed"] is False

    # Monday 2026-09-07 10:00 HKT == 02:00 UTC (HK open, US Labor Day closed).
    now_utc = datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc)
    snapshot, option_ctx = _snapshot_and_option_ctx(repo, now_utc)
    assert option_ctx["cash_secured_total_by_ccy"] == {"USD": 50_000.0}
    assert option_ctx["cash_secured_pending_by_symbol_by_ccy"] == {"PDD": {"USD": 20_000.0}}

    portfolio = cash_portfolio(
        {
            "cash_by_currency": {"USD": 100_000.0, "HKD": 200_000.0},
            "source_observed_at": now_utc.isoformat(),
        },
        account="lx",
        evaluated_at=now_utc,
    )

    # Endpoint 1: query_cash_headroom (JSON + CLI + Agent Tool + Bot)
    monkeypatch.setattr(headroom_query, "load_account_portfolio_context", lambda **_kw: portfolio)
    monkeypatch.setattr(headroom_query, "_load_option_position_records", lambda *_a, **_kw: ([], snapshot))
    monkeypatch.setattr(headroom_query, "build_option_positions_context", lambda *_a, **_kw: option_ctx)

    headroom = headroom_query.query_sell_put_cash(
        account="lx",
        market="富途",
        output_format="json",
        base_dir=tmp_path,
        runtime_config={},
        no_exchange_rates=True,
        write_cache=False,
    )
    capsys.readouterr()
    assert headroom["assessment"]["status"] == "cash_headroom_only"
    assert headroom["cash_occupancy_scope_status"] == "available"
    usd = headroom["cash_occupancy_by_currency"]["USD"]
    assert usd["confirmed"] == 30_000.0
    assert usd["pending_reserved_cap"] == 20_000.0
    assert usd["total_secured"] == 50_000.0
    assert usd["conservative_available"] == 50_000.0
    assert headroom["cash_secured_used_usd"] == 50_000.0
    assert headroom["cash_free_usd"] == 50_000.0
    assert len(headroom["pending_reservations"]) == 1
    assert headroom["pending_reservations"][0]["next_check_at_local"] == "2026-09-08T11:30:00-04:00"
    assert headroom["pending_reservations"][0]["deadline_elapsed"] is False

    headroom_query.query_sell_put_cash(
        account="lx",
        market="富途",
        output_format="text",
        base_dir=tmp_path,
        runtime_config={},
        no_exchange_rates=True,
        write_cache=False,
    )
    cli_text = capsys.readouterr().out
    assert "09-08 11:30 EDT" in cli_text
    assert "30,000.00" in cli_text and "20,000.00" in cli_text and "50,000.00" in cli_text

    bot_text = _render_cash_headroom(headroom, {})

    assert "美东 09-08 11:30" in bot_text
    assert "已确定占用 USD 30,000" in bot_text
    assert "待交收预留上限 USD 20,000" in bot_text
    assert "保守可用下限 USD 50,000" in bot_text
    assert "zero_price_close_pending_settlement" not in bot_text
    assert "T11:30:00" not in bot_text

    # Agent tool contract exposes the new fields cleanly
    assert "cash_occupancy_by_currency" in _CASH_HEADROOM_OUTPUT_CONTRACT["fact_fields"]
    assert "pending_reservations" in _CASH_HEADROOM_OUTPUT_CONTRACT["fact_fields"]
    assert "cash_occupancy_scope_status" in _CASH_HEADROOM_OUTPUT_CONTRACT["model_value_fields"]

    # Endpoint 2: Daily Decision Brief (_build_funds + domain normalize + renderer)
    gaps: list[dict] = []
    funds, reliable = _build_funds(
        portfolio_context=portfolio,
        option_positions_context=option_ctx,
        data_gaps=gaps,
    )
    assert reliable is True
    assert funds["cash_occupancy_scope_status"] == "available"
    assert funds["cash_occupancy_by_currency"]["USD"]["confirmed"] == 30_000.0
    assert funds["cash_occupancy_by_currency"]["USD"]["pending_reserved_cap"] == 20_000.0
    assert funds["cash_occupancy_by_currency"]["USD"]["conservative_available"] == 50_000.0
    assert funds["option_opening_available_by_currency"]["USD"] == 50_000.0
    rendered_brief = render_fixed_report({"account": "lx", "market": "HK", "funds": funds})
    assert "美东 09-08 11:30" in rendered_brief
    assert "30,000" in rendered_brief and "20,000" in rendered_brief and "50,000" in rendered_brief
    assert "zero_price_close_pending_settlement" not in rendered_brief
    assert "T11:30:00" not in rendered_brief

    # Endpoint 3a: Ordinary CSP opening capacity (50k conservative -> 5 contracts @ $100 strike)
    portfolio_with_opt = {
        **cash_portfolio(
            {"cash_by_currency": {"USD": 100_000.0}, "source_observed_at": now_utc.isoformat()},
            account="lx",
            evaluated_at=now_utc,
        ),
        "option_ctx": option_ctx,
    }
    converter = CurrencyConverter(ExchangeRates(usd_per_cny=1 / 7.0, cny_per_hkd=0.9))
    cap = sell_put_opening_capacity(
        symbol="NVDA",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=portfolio_with_opt,
        exchange_rate_converter=converter,
    )
    assert cap["put_cash_capacity_available"] is True
    assert cap["max_new_contracts"] == 5  # 50,000 / 10,000 = 5 (NOT 3 from double deduction)

    # Endpoint 3b: Wheel Put opening capacity (50k conservative -> 5 contracts @ $100 strike)
    wheel_fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=portfolio,
        option_context=option_ctx,
        wheel_read_model={"account": "lx", "wheel_branches": []},
        fx_snapshot={},
    )
    assert wheel_fact["status"] == "available"
    assert wheel_fact["cash_secured_by_currency"]["USD"] == 50_000.0
    alloc = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=wheel_fact,
        ordinary_put_claims=[],
        active_wheel_put_intents=[],
        wheel_put_claims=[
            {
                "claim_id": "wheel:put:us-nvda",
                "wheel_branch_id": "us-nvda",
                "account": "lx",
                "symbol": "NVDA",
                "currency": "USD",
                "strike": 100.0,
                "multiplier": 100,
                "requested_contracts": 6,
            }
        ],
        convert_currency=lambda amt, src, dst: amt if src == dst else None,
    )
    assert alloc["allocations"][0]["granted_contracts"] == 5


def test_us_winter_est_cli_timezone_abbreviation_dynamic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """US winter MLK Day 2026-01-19 closed -> next check is 2026-01-20 11:30 EST (not hardcoded EDT)."""
    repo, _, _ = _make_pending_us_labor_day_repo(tmp_path, expiration_ymd="2026-01-16")
    now_utc = datetime(2026, 1, 19, 2, 0, 0, tzinfo=timezone.utc)
    snapshot, option_ctx = _snapshot_and_option_ctx(repo, now_utc)
    portfolio = cash_portfolio(
        {"cash_by_currency": {"USD": 100_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        evaluated_at=now_utc,
    )
    monkeypatch.setattr(headroom_query, "load_account_portfolio_context", lambda **_kw: portfolio)
    monkeypatch.setattr(headroom_query, "_load_option_position_records", lambda *_a, **_kw: ([], snapshot))
    monkeypatch.setattr(headroom_query, "build_option_positions_context", lambda *_a, **_kw: option_ctx)

    headroom = headroom_query.query_sell_put_cash(
        account="lx",
        market="富途",
        output_format="text",
        base_dir=tmp_path,
        runtime_config={},
        no_exchange_rates=True,
        write_cache=False,
    )
    cli_text = capsys.readouterr().out
    assert headroom["pending_reservations"][0]["next_check_at_local"] == "2026-01-20T11:30:00-05:00"
    assert "01-20 11:30 EST" in cli_text
    assert "EDT" not in cli_text


def test_hk_expiry_next_day_hk_holiday_us_continues_trading(tmp_path: Path) -> None:
    """Tuesday 2026-06-30 HK put expires; Wed 2026-07-01 is HK holiday while US trades."""
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    contract = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="0700.HK",
        option_type="put",
        strike=400,
        expiration_ymd="2026-06-30",
    )
    start = expiration_observation_start_ms("2026-06-30", "HK")
    assert start is not None
    fields = {"contract_key": contract, "currency": "HKD", "source": "futu", "multiplier": 100}
    persist_trade_event_object(
        repo,
        event=TradeEvent(
            event_id="open-0700",
            event_type="open",
            event_time_ms=start - 5 * 86_400_000,
            contracts=1,
            price=5.0,
            lot_id="lot-0700",
            raw_payload={"side": "sell"},
            **fields,
        ),
    )
    accepted = record_zero_price_option_close_atomically(
        repo,
        contract_identity={
            "account": "lx",
            "broker": "futu",
            "futu_account_id": "REAL_1",
            "symbol": "0700.HK",
            "option_type": "put",
            "position_side": "short",
            "strike": 400,
            "expiration_ymd": "2026-06-30",
            "currency": "HKD",
            "multiplier": 100,
            "market": "HK",
        },
        evidence={
            "evidence_id": "zero-0700-1",
            "evidence_type": "option_zero_price_close",
            "source_type": "broker_deal",
            "source_event_id": "futu:lx:REAL_1:zero-0700-1",
            "contracts": 1,
            "price": 0,
            "event_time_ms": start - 3_600_000,
            "received_at_ms": start + 60_000,
            "side": "buy",
            "futu_account_id": "REAL_1",
        },
        base_event=TradeEvent(
            event_id="close-0700",
            event_type="close",
            event_time_ms=start - 3_600_000,
            contracts=1,
            price=0,
            target_lot_id="lot-0700",
            raw_payload={"side": "buy"},
            **fields,
        ),
    )
    assert accepted["status"] == "accepted"

    # US evening trading on 2026-07-01 15:00 UTC (HK was closed 2026-07-01, next HK open is 2026-07-02).
    now_utc = datetime(2026, 7, 1, 15, 0, 0, tzinfo=timezone.utc)
    _, option_ctx = _snapshot_and_option_ctx(repo, now_utc)
    res = option_ctx["cash_secured_pending_reservations"]
    assert len(res) == 1
    assert res[0]["origin_market"] == "HK"
    assert res[0]["currency"] == "HKD"
    assert res[0]["reserved_cap"] == 40_000.0
    assert res[0]["next_check_at_local"] == "2026-07-02T11:30:00+08:00"
    assert res[0]["next_check_at_utc"] == "2026-07-02T03:30:00+00:00"
    assert res[0]["deadline_elapsed"] is False

    portfolio = cash_portfolio(
        {"cash_by_currency": {"HKD": 100_000.0, "USD": 20_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        evaluated_at=now_utc,
    )
    funds, reliable = _build_funds(
        portfolio_context=portfolio,
        option_positions_context=option_ctx,
        data_gaps=[],
    )
    assert reliable is True
    assert funds["cash_occupancy_by_currency"]["HKD"]["confirmed"] == 0.0
    assert funds["cash_occupancy_by_currency"]["HKD"]["pending_reserved_cap"] == 40_000.0
    assert funds["cash_occupancy_by_currency"]["HKD"]["conservative_available"] == 60_000.0
    rendered = render_fixed_report({"account": "lx", "market": "US", "funds": funds})
    assert "香港 07-02 11:30" in rendered


# ---------------------------------------------------------------------------
# 2. #1064/#1065 Lifecycle safety preservation
# ---------------------------------------------------------------------------


def test_lifecycle_unassigned_releases_and_timeout_never_releases(tmp_path: Path) -> None:
    """Timeout / delayed receipt keeps reservation; confirmed expire_close releases it."""
    repo, start, case_id = _make_pending_us_labor_day_repo(tmp_path, bind_timing_policy=True)

    # Delayed receipt past Tuesday 2026-09-08 11:30 EDT -> still reserved, deadline_elapsed=True.
    late_utc = datetime(2026, 9, 8, 17, 0, 0, tzinfo=timezone.utc)
    _, late_ctx = _snapshot_and_option_ctx(repo, late_utc)
    assert late_ctx["cash_secured_total_by_ccy"]["USD"] == 50_000.0
    assert late_ctx["cash_secured_pending_by_symbol_by_ccy"] == {"PDD": {"USD": 20_000.0}}
    assert late_ctx["cash_secured_pending_reservations"][0]["deadline_elapsed"] is True
    assert late_ctx["cash_secured_pending_reservations"][0]["reason"] == "settlement_evidence_deadline_elapsed"

    # Duplicate zero-price close report -> skipped, zero double deduction.
    contract = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="PDD",
        option_type="put",
        strike=100,
        expiration_ymd="2026-09-04",
    )
    dup = record_zero_price_option_close_atomically(
        repo,
        contract_identity={
            "account": "lx",
            "broker": "futu",
            "futu_account_id": "REAL_1",
            "symbol": "PDD",
            "option_type": "put",
            "position_side": "short",
            "strike": 100,
            "expiration_ymd": "2026-09-04",
            "currency": "USD",
            "multiplier": 100,
            "market": "US",
        },
        evidence={
            "evidence_id": "zero-pdd-1",
            "evidence_type": "option_zero_price_close",
            "source_type": "broker_deal",
            "source_event_id": "futu:lx:REAL_1:zero-pdd-1",
            "contracts": 2,
            "price": 0,
            "event_time_ms": start - 6 * 3_600_000,
            "received_at_ms": start + 120_000,
            "side": "buy",
            "futu_account_id": "REAL_1",
        },
        base_event=TradeEvent(
            event_id="close-pdd-pending",
            event_type="close",
            event_time_ms=start - 6 * 3_600_000,
            contracts=2,
            price=0,
            target_lot_id="lot-pdd-pending",
            raw_payload={"side": "buy"},
            contract_key=contract,
            currency="USD",
            source="futu",
            multiplier=100,
        ),
    )
    assert dup["status"] == "existing"
    _, dup_ctx = _snapshot_and_option_ctx(repo, late_utc)
    assert dup_ctx["cash_secured_total_by_ccy"]["USD"] == 50_000.0
    assert dup_ctx["cash_secured_pending_by_symbol_by_ccy"] == {"PDD": {"USD": 20_000.0}}

    # Confirmed unassigned via expire_close reconciliation -> releases 20k reservation.
    expiry = reconcile_lifecycle_evidence(
        repo,
        evidence={
            "evidence_id": "exp-pdd-1",
            "source_type": "broker_settlement_observation",
            "source_event_id": "futu:lx:REAL_1:exp-pdd-1",
            "evidence_type": "expire_close",
            "account": "lx",
            "symbol": "PDD",
            "option_type": "put",
            "position_side": "short",
            "strike": 100,
            "expiration_ymd": "2026-09-04",
            "contracts": 2,
            "event_time_ms": int(late_utc.timestamp() * 1000),
            "pending_close_anchor_evidence_id": "zero-pdd-1",
            "target_lot_id": "lot-pdd-pending",
        },
        case_id=case_id,
        apply_changes=True,
        now_ms=int(late_utc.timestamp() * 1000),
    )
    assert expiry.status == "applied"
    _, released_ctx = _snapshot_and_option_ctx(repo, late_utc)
    assert released_ctx["cash_secured_total_by_ccy"] == {"USD": 30_000.0}
    assert released_ctx["cash_secured_pending_by_symbol_by_ccy"] == {}
    assert released_ctx["cash_secured_pending_reservations"] == []
    proj = project_cash_occupancy(
        account="lx",
        cash_by_currency={"USD": 100_000.0},
        cash_usable=True,
        option_ctx=released_ctx,
    )
    assert proj.by_currency["USD"]["confirmed"] == 30_000.0
    assert proj.by_currency["USD"]["pending_reserved_cap"] == 0.0
    assert proj.by_currency["USD"]["conservative_available"] == 70_000.0


@pytest.mark.parametrize("assigned_contracts,expected_pending", [(2, 0.0), (1, 10_000.0)])
def test_lifecycle_full_and_partial_assignment_without_double_deduction(
    tmp_path: Path, assigned_contracts: int, expected_pending: float
) -> None:
    """Full assignment (2/2) clears pending cap; partial assignment (1/2) leaves 1 contract ($10k) pending."""
    if assigned_contracts == 2:
        repo, _, case_id = _make_pending_us_labor_day_repo(tmp_path, contracts=2)
        anchor_id = "zero-pdd-1"
        target_lot = "lot-pdd-pending"
    else:
        # Create two 1-contract lots in the same contract/case; assign lot-1 while lot-2 remains pending.
        repo, start, case_id = _make_pending_us_labor_day_repo(tmp_path, contracts=1)
        contract = ContractKey.from_values(
            broker="futu",
            account="lx",
            underlying_symbol="PDD",
            option_type="put",
            strike=100,
            expiration_ymd="2026-09-04",
        )
        event_fields = {"contract_key": contract, "currency": "USD", "source": "futu", "multiplier": 100}
        persist_trade_event_object(
            repo,
            event=TradeEvent(
                event_id="open-pdd-pending-2",
                event_type="open",
                event_time_ms=start - 5 * 86_400_000 + 1,
                contracts=1,
                price=2.0,
                lot_id="lot-pdd-pending-2",
                raw_payload={"side": "sell"},
                **event_fields,
            ),
        )
        accepted2 = record_zero_price_option_close_atomically(
            repo,
            contract_identity={
                "account": "lx",
                "broker": "futu",
                "futu_account_id": "REAL_1",
                "symbol": "PDD",
                "option_type": "put",
                "position_side": "short",
                "strike": 100,
                "expiration_ymd": "2026-09-04",
                "currency": "USD",
                "multiplier": 100,
                "market": "US",
            },
            evidence={
                "evidence_id": "zero-pdd-2",
                "evidence_type": "option_zero_price_close",
                "source_type": "broker_deal",
                "source_event_id": "futu:lx:REAL_1:zero-pdd-2",
                "contracts": 1,
                "price": 0,
                "event_time_ms": start - 6 * 3_600_000 + 1,
                "received_at_ms": start + 61_000,
                "side": "buy",
                "futu_account_id": "REAL_1",
            },
            base_event=TradeEvent(
                event_id="close-pdd-pending-2",
                event_type="close",
                event_time_ms=start - 6 * 3_600_000 + 1,
                contracts=1,
                price=0,
                target_lot_id="lot-pdd-pending-2",
                raw_payload={"side": "buy"},
                **event_fields,
            ),
        )
        assert accepted2["status"] == "accepted"
        anchor_id = "zero-pdd-1"
        target_lot = "lot-pdd-pending"

    assign_utc = datetime(2026, 9, 8, 15, 0, 0, tzinfo=timezone.utc)
    assign_ms = int(assign_utc.timestamp() * 1000)
    res = reconcile_lifecycle_evidence(
        repo,
        evidence={
            "evidence_id": f"assign-pdd-{assigned_contracts}",
            "source_type": "broker_settlement_observation",
            "source_event_id": f"futu:lx:REAL_1:assign-pdd-{assigned_contracts}",
            "evidence_type": "assignment",
            "account": "lx",
            "symbol": "PDD",
            "option_type": "put",
            "position_side": "short",
            "strike": 100,
            "expiration_ymd": "2026-09-04",
            "contracts": assigned_contracts,
            "pending_close_anchor_evidence_id": anchor_id,
            "stock_settlement": {
                "futu_account_id": "REAL_1",
                "symbol": "PDD",
                "side": "buy",
                "shares": assigned_contracts * 100,
                "price": 100.0,
                "event_time_ms": assign_ms,
                "source_event_id": f"futu:lx:REAL_1:stock-assign-{assigned_contracts}",
            },
            "event_time_ms": assign_ms,
            "target_lot_id": target_lot,
        },
        case_id=case_id,
        apply_changes=True,
        now_ms=assign_ms,
    )
    assert res.status == "applied"
    _, ctx = _snapshot_and_option_ctx(repo, assign_utc)
    # Broker cash already reflects stock purchase of assigned_contracts * 10,000.
    broker_cash_after_assign = 100_000.0 - assigned_contracts * 10_000.0
    proj = project_cash_occupancy(
        account="lx",
        cash_by_currency={"USD": broker_cash_after_assign},
        cash_usable=True,
        option_ctx=ctx,
    )
    usd = proj.by_currency["USD"]
    assert usd["confirmed"] == 30_000.0
    assert usd["pending_reserved_cap"] == expected_pending
    assert usd["total_secured"] == 30_000.0 + expected_pending
    # In both full (80k - 30k = 50k) and partial (90k - 30k - 10k = 50k), conservative available is exact!
    assert usd["conservative_available"] == 50_000.0


# ---------------------------------------------------------------------------
# 3. Domain invariants, duplicate lot_id, non-finite inputs, RMB->CNY, non-HK/US
# ---------------------------------------------------------------------------


def test_domain_projection_invariants_and_edge_cases() -> None:
    # pending > total -> fail-closed
    bad_pending = project_cash_occupancy(
        account="lx",
        cash_by_currency={"USD": 100_000.0},
        cash_usable=True,
        option_ctx={
            "context_status": "available",
            "decision_snapshot_status": "trusted",
            "cash_secured_total_by_ccy": {"USD": 10_000.0},
            "cash_secured_pending_by_symbol_by_ccy": {"PDD": {"USD": 20_000.0}},
            "cash_secured_unavailable_by_symbol": {},
            "cash_secured_unavailable_by_ccy": {},
        },
    )
    assert bad_pending.scope_status == "unavailable"
    assert bad_pending.by_currency["USD"]["unavailable_reason"] == "cash_secured_pending_exceeds_total"

    # Non-finite floats & bool -> fail-closed
    for bad_val in (math.nan, math.inf, -math.inf, True):
        bad_num = project_cash_occupancy(
            account="lx",
            cash_by_currency={"USD": bad_val},
            cash_usable=True,
            option_ctx={
                "context_status": "available",
                "decision_snapshot_status": "trusted",
                "cash_secured_total_by_ccy": {"USD": 1_000.0},
                "cash_secured_pending_by_symbol_by_ccy": {},
                "cash_secured_unavailable_by_symbol": {},
                "cash_secured_unavailable_by_ccy": {},
            },
        )
        assert bad_num.scope_status == "unavailable"
        assert bad_num.global_unavailable_reason == "cash_by_currency_invalid"

    # RMB -> CNY normalization
    rmb_proj = project_cash_occupancy(
        account="lx",
        cash_by_currency={"RMB": 50_000.0},
        cash_usable=True,
        option_ctx={
            "context_status": "available",
            "decision_snapshot_status": "trusted",
            "cash_secured_total_by_ccy": {"RMB": 10_000.0},
            "cash_secured_pending_by_symbol_by_ccy": {},
            "cash_secured_unavailable_by_symbol": {},
            "cash_secured_unavailable_by_ccy": {},
        },
    )
    assert rmb_proj.scope_status == "available"
    assert "CNY" in rmb_proj.by_currency and "RMB" not in rmb_proj.by_currency
    assert rmb_proj.by_currency["CNY"]["conservative_available"] == 40_000.0

    # Non-HK/US market returns None next_check_at_* (no crash / no fabricated timestamp)
    timing_sg = resolve_pending_next_check_time(
        origin_market="SG",
        expiration_ymd="2026-09-04",
        lifecycle_state="pending_settlement",
        now_utc=datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc),
        market_day_status_fn=scheduled_market_day_status,
    )
    assert timing_sg["next_check_at_local"] is None
    assert timing_sg["next_check_at_utc"] is None
    assert timing_sg["deadline_elapsed"] is False

    # Duplicate lot_id: identical dedupes; conflicting fails closed into conflicts_by_ccy
    dup_lot = {
        "lot_id": "lot-dup",
        "account": "lx",
        "symbol": "PDD",
        "currency": "USD",
        "origin_market": "US",
        "expiration_ymd": "2026-09-04",
        "pending_contracts": 1,
        "reserved_cap": 10_000.0,
        "lifecycle_state": "pending_settlement",
    }
    now_dt = datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc)
    res_same, conflicts_same = build_pending_cash_reservations(
        [dup_lot, dict(dup_lot)],
        now_utc=now_dt,
        market_day_status_fn=scheduled_market_day_status,
    )
    assert len(res_same) == 1 and conflicts_same == {}

    conflict_lot = {**dup_lot, "reserved_cap": 20_000.0}
    res_conf, conflicts_diff = build_pending_cash_reservations(
        [dup_lot, conflict_lot],
        now_utc=now_dt,
        market_day_status_fn=scheduled_market_day_status,
    )
    assert conflicts_diff == {"USD": ["PDD"]}
    assert all(item["symbol"] != "PDD" for item in res_conf) or res_conf == []


# ---------------------------------------------------------------------------
# 4. Strict single-currency isolation: positive & negative cases across all 3 endpoints
# ---------------------------------------------------------------------------


def test_single_currency_isolation_positive_and_negative_across_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_utc = datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc)
    partial_opt = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "as_of_utc": now_utc.isoformat(),
        "cash_secured_total_by_ccy": {"HKD": 50_000.0, "USD": 10_000.0},
        "cash_secured_by_symbol_by_ccy": {"0700.HK": {"HKD": 50_000.0}, "AAPL": {"USD": 10_000.0}},
        "cash_secured_pending_by_symbol_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {"PDD": "short_put_cash_secured_basis_missing"},
        "cash_secured_unavailable_by_ccy": {"USD": ["PDD"]},
    }

    # --- A. query_cash_headroom: partial isolation + cash_free_usd=None when no USD cash held ---
    hk_only_portfolio = cash_portfolio(
        {"cash_by_currency": {"HKD": 200_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        evaluated_at=now_utc,
    )
    monkeypatch.setattr(headroom_query, "load_account_portfolio_context", lambda **_kw: hk_only_portfolio)
    monkeypatch.setattr(headroom_query, "_load_option_position_records", lambda *_a, **_kw: ([], None))
    monkeypatch.setattr(headroom_query, "build_option_positions_context", lambda *_a, **_kw: partial_opt)

    partial_res = headroom_query.query_sell_put_cash(
        account="lx",
        market="富途",
        output_format="json",
        base_dir=tmp_path,
        runtime_config={},
        no_exchange_rates=True,
        write_cache=False,
    )
    assert partial_res["assessment"]["status"] == "cash_headroom_partial"
    assert partial_res["cash_occupancy_scope_status"] == "partial"
    assert partial_res["cash_occupancy_by_currency"]["HKD"]["status"] == "available"
    assert partial_res["cash_occupancy_by_currency"]["HKD"]["conservative_available"] == 150_000.0
    assert partial_res["cash_occupancy_by_currency"]["USD"]["status"] == "unavailable"
    assert partial_res["cash_free_usd"] is None
    assert partial_res["cash_secured_used_usd"] is None
    assert "cash_occupancy_by_currency" in partial_res["assessment"]["supported_claims"]
    assert "cash_headroom_partial" in partial_res["assessment"]["guidance"]

    # Also verify cash_free_usd stays None when available AND no USD cash is held!
    clean_hk_opt = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "as_of_utc": now_utc.isoformat(),
        "cash_secured_total_by_ccy": {"HKD": 50_000.0},
        "cash_secured_by_symbol_by_ccy": {"0700.HK": {"HKD": 50_000.0}},
        "cash_secured_pending_by_symbol_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {},
        "cash_secured_unavailable_by_ccy": {},
    }
    monkeypatch.setattr(headroom_query, "build_option_positions_context", lambda *_a, **_kw: clean_hk_opt)
    hk_only_clean = headroom_query.query_sell_put_cash(
        account="lx",
        market="富途",
        output_format="json",
        base_dir=tmp_path,
        runtime_config={},
        no_exchange_rates=True,
        write_cache=False,
    )
    assert hk_only_clean["assessment"]["status"] == "cash_headroom_only"
    assert hk_only_clean["cash_free_usd"] is None

    # Bot renderer in partial mode AND in available-without-CNY-FX mode must NOT swallow per-currency lines!
    bot_partial = _render_cash_headroom(partial_res, {})
    assert "HKD 150,000" in bot_partial
    assert "USD" in bot_partial and "暂不可评估" in bot_partial
    bot_no_fx = _render_cash_headroom(hk_only_clean, {})
    assert "HKD 150,000" in bot_no_fx

    # --- B. Ordinary CSP: positive (HKD sufficient), negative (HKD insufficient needing USD, CNY deficit, USD deficit) ---
    converter = CurrencyConverter(ExchangeRates(usd_per_cny=1 / 7.0, cny_per_hkd=0.9))
    portfolio_hk_usd = cash_portfolio(
        {
            "cash_by_currency": {"HKD": 100_000.0, "USD": 50_000.0},
            "source_observed_at": now_utc.isoformat(),
            "option_ctx": partial_opt,
        },
        account="lx",
        evaluated_at=now_utc,
    )
    # HKD net = 100k - 50k = 50k -> 1 contract @ 400*100=40k; must NOT borrow USD for 2nd contract.
    cap_hk = sell_put_opening_capacity(
        symbol="0700.HK",
        strike=400.0,
        multiplier=100,
        currency="HKD",
        portfolio_ctx=portfolio_hk_usd,
        exchange_rate_converter=converter,
    )
    assert cap_hk["put_cash_capacity_available"] is True
    assert cap_hk["max_new_contracts"] == 1
    assert cap_hk["cash_capacity_basis"] == "same_currency_isolated:HKD"

    # Negative: HKD needs 60k (insufficient locally, would need USD borrow) -> fail-closed (never borrows USD)
    cap_hk_short = sell_put_opening_capacity(
        symbol="0700.HK",
        strike=600.0,
        multiplier=100,
        currency="HKD",
        portfolio_ctx=portfolio_hk_usd,
        exchange_rate_converter=converter,
    )
    assert cap_hk_short["put_cash_capacity_available"] is False
    assert cap_hk_short["put_cash_capacity_reason"] == "cross_currency_cash_blocked_by_unavailable_currency:USD"
    assert cap_hk_short["max_new_contracts"] == 0

    # Negative: USD candidate blocked when USD is contaminated
    cap_usd = sell_put_opening_capacity(
        symbol="AAPL",
        strike=100.0,
        multiplier=100,
        currency="USD",
        portfolio_ctx=portfolio_hk_usd,
        exchange_rate_converter=converter,
    )
    assert cap_usd["put_cash_capacity_available"] is False

    # DataFrame enrichment column contract in partial mode (Blocker-2 verification)
    df_mixed = pd.DataFrame(
        [
            {"symbol": "0700.HK", "strike": 400.0, "multiplier": 100, "currency": "HKD"},
            {"symbol": "AAPL", "strike": 100.0, "multiplier": 100, "currency": "USD"},
        ]
    )
    enriched = enrich_sell_put_candidates_with_cash(
        df_labeled=df_mixed,
        symbol="0700.HK",
        portfolio_ctx=portfolio_hk_usd,
        exchange_rate_converter=converter,
    )
    assert int(enriched["max_new_contracts"].iloc[0]) == 1
    assert enriched["cash_capacity_basis"].iloc[0] == "same_currency_isolated:HKD"
    assert pd.isna(enriched["cash_secured_unavailable_reason"].iloc[0])
    assert pd.isna(enriched["cash_free_total_cny"].iloc[0])
    assert pd.isna(enriched["cash_available_total_cny"].iloc[0])
    assert pd.isna(enriched["cash_free_usd"].iloc[0])
    assert pd.isna(enriched["cash_secured_used_usd"].iloc[0])
    # USD row marked unavailable with per-row reason
    assert int(enriched["max_new_contracts"].iloc[1]) == 0
    assert pd.isna(enriched["cash_capacity_basis"].iloc[1])
    assert enriched["cash_secured_unavailable_reason"].iloc[1] == "PDD:short_put_cash_secured_basis_missing"

    # Negative (monotonicity): uncontaminated third-currency CNY deficit deducted via FX; missing FX fails closed
    cny_deficit = compute_sell_put_effective_cash(
        cash_by_currency={"HKD": 100_000.0, "USD": 50_000.0, "CNY": -18_000.0},
        cash_secured_by_currency={"HKD": 50_000.0},
        native_currency="HKD",
        convert_currency=lambda amt, src, dst: amt / 0.9 if (src, dst) == ("CNY", "HKD") else None,
        blocked_currencies=("USD",),
    )
    assert cny_deficit.available is True
    assert cny_deficit.cash_free == pytest.approx(30_000.0)  # 50k HKD - 20k HKD (-18k CNY / 0.9)

    cny_deficit_no_fx = compute_sell_put_effective_cash(
        cash_by_currency={"HKD": 100_000.0, "USD": 50_000.0, "CNY": -18_000.0},
        cash_secured_by_currency={"HKD": 50_000.0},
        native_currency="HKD",
        convert_currency=lambda _amt, _src, _dst: None,
        blocked_currencies=("USD",),
    )
    assert cny_deficit_no_fx.available is False
    assert cny_deficit_no_fx.cash_free is None

    # Negative (monotonicity): contaminated USD has known deficit -> immediate fail-closed!
    usd_deficit = compute_sell_put_effective_cash(
        cash_by_currency={"HKD": 100_000.0, "USD": -5_000.0},
        cash_secured_by_currency={"HKD": 50_000.0},
        native_currency="HKD",
        convert_currency=lambda amt, src, dst: amt * 7.8 if (src, dst) == ("USD", "HKD") else None,
        blocked_currencies=("USD",),
    )
    assert usd_deficit.available is False
    assert usd_deficit.cash_free is None
    assert usd_deficit.reason == "cross_currency_deficit_in_unavailable_currency:USD"

    # Negative: UNKNOWN currency / incomplete unavailable_by_ccy / untrusted snapshot -> fail-closed
    for bad_ctx in (
        {**partial_opt, "cash_secured_unavailable_by_ccy": {"UNKNOWN": ["PDD"]}},
        {**partial_opt, "cash_secured_unavailable_by_ccy": {}},
        {**partial_opt, "decision_snapshot_status": "untrusted"},
    ):
        avail = classify_cash_secured_availability(bad_ctx)
        assert avail.scope_status == "unavailable"
        proj = project_cash_occupancy(
            account="lx",
            cash_by_currency={"HKD": 100_000.0},
            cash_usable=True,
            option_ctx=bad_ctx,
        )
        assert proj.scope_status == "unavailable"

    # Negative: Brief _build_funds missing option_positions_context as_of_utc -> fail-closed
    no_as_of_opt = {k: v for k, v in clean_hk_opt.items() if k != "as_of_utc"}
    funds_no_as_of, cash_total_reliable_no_as_of = _build_funds(
        portfolio_context=hk_only_portfolio,
        option_positions_context=no_as_of_opt,
        data_gaps=[],
    )
    assert cash_total_reliable_no_as_of is True
    assert funds_no_as_of["option_opening_reliable"] is False
    assert funds_no_as_of["cash_occupancy_scope_status"] == "unavailable"
    assert funds_no_as_of["available"] is False


# ---------------------------------------------------------------------------
# 5. Wheel Put partial isolation, finalize_wheel_put_capacity, revalidate & intent create
# ---------------------------------------------------------------------------


def test_wheel_put_finalize_partial_marks_blocked_branch_unavailable_and_revalidates() -> None:
    now_utc = datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc)
    portfolio = cash_portfolio(
        {"cash_by_currency": {"HKD": 22_000.0, "USD": 40_000.0}, "source_observed_at": now_utc.isoformat()},
        account="lx",
        evaluated_at=now_utc,
    )
    partial_opt = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "as_of_utc": now_utc.isoformat(),
        "cash_secured_total_by_ccy": {},
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {"NVDA": "short_put_cash_secured_basis_missing"},
        "cash_secured_unavailable_by_ccy": {"USD": ["NVDA"]},
    }
    clean_opt = {
        **partial_opt,
        "cash_secured_unavailable_by_symbol": {},
        "cash_secured_unavailable_by_ccy": {},
    }
    hk_branch = {
        "account": "lx",
        "symbol": "0700.HK",
        "wheel_branch_id": "hk-put",
        "direction": "put",
        "lifecycle_status": "active",
        "phase": "ready",
        "currency": "HKD",
        "remaining_contracts": 2,
        "principal_anchor": 20_020,
        "batch_generation_hash": "a" * 64,
        "projection_hash": "b" * 64,
        "active_intent_reservations": [
            {"intent_id": "pending-1", "account": "lx", "currency": "HKD", "reserved_cash_amount": 3_000.0}
        ],
    }
    us_branch = {
        "account": "lx",
        "symbol": "AAPL",
        "wheel_branch_id": "us-put",
        "direction": "put",
        "lifecycle_status": "active",
        "phase": "ready",
        "currency": "USD",
        "remaining_contracts": 1,
        "principal_anchor": 20_000,
        "batch_generation_hash": "c" * 64,
        "projection_hash": "d" * 64,
        "active_intent_reservations": [],
    }
    model = {"account": "lx", "wheel_branches": [hk_branch, us_branch]}
    partial_fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=portfolio,
        option_context=partial_opt,
        wheel_read_model=model,
        fx_snapshot={},
    )
    clean_fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=portfolio,
        option_context=clean_opt,
        wheel_read_model=model,
        fx_snapshot={},
    )
    assert partial_fact["status"] == "partial"
    assert partial_fact["blocked_currencies"] == ["USD"]
    assert clean_fact["status"] == "available"
    assert "blocked_currencies" not in clean_fact

    scan = {
        "scope_results": [
            {"wheel_branch_id": "hk-put", "symbol": "0700.HK", "status": "completed", "reason_code": None},
            {"wheel_branch_id": "us-put", "symbol": "AAPL", "status": "completed", "reason_code": None},
        ],
        "raw_candidates": {
            "hk-put": [
                {
                    "candidate_id": "cand-hk-1",
                    "symbol": "0700.HK",
                    "currency": "HKD",
                    "strike": 99.0,
                    "multiplier": 100,
                    "contracts": 1,
                    "accepted": True,
                    "cash_reservation_currency": "HKD",
                    "cash_reservation_amount": 9_900.0,
                }
            ],
            "us-put": [
                {
                    "candidate_id": "cand-us-1",
                    "symbol": "AAPL",
                    "currency": "USD",
                    "strike": 150.0,
                    "multiplier": 100,
                    "contracts": 1,
                    "accepted": True,
                    "cash_reservation_currency": "USD",
                    "cash_reservation_amount": 15_000.0,
                }
            ],
        },
        "capacity_claims": [
            {
                "claim_id": "wheel:put:hk-put",
                "wheel_branch_id": "hk-put",
                "account": "lx",
                "symbol": "0700.HK",
                "currency": "HKD",
                "strike": 99.0,
                "multiplier": 100,
                "requested_contracts": 2,
            },
            {
                "claim_id": "wheel:put:us-put",
                "wheel_branch_id": "us-put",
                "account": "lx",
                "symbol": "AAPL",
                "currency": "USD",
                "strike": 150.0,
                "multiplier": 100,
                "requested_contracts": 1,
            },
        ],
    }
    finalized = finalize_wheel_put_capacity(
        account="lx",
        wheel_read_model=model,
        wheel_scan=scan,
        opening_put_candidates=[],
        cash_capacity_fact=partial_fact,
        exchange_rate_converter=CurrencyConverter(ExchangeRates()),
    )
    batches_by_id = {b["wheel_branch_id"]: b for b in finalized["batches"]}
    scopes_by_symbol = {s["symbol"]: s for s in finalized["scope_results"]}

    # HKD branch completes with 1 contract
    assert batches_by_id["hk-put"]["candidate_status"] == "completed"
    assert batches_by_id["hk-put"]["final_candidate"]["granted_contracts"] == 1
    assert scopes_by_symbol["0700.HK"]["status"] == "completed"

    # USD branch MUST be marked unavailable with empty raw_candidates (Blocker-3 verification)
    assert batches_by_id["us-put"]["candidate_status"] == "unavailable"
    assert batches_by_id["us-put"]["reason_code"] == "wheel_cash_capacity_unavailable"
    assert batches_by_id["us-put"]["raw_candidates"] == []
    assert batches_by_id["us-put"]["final_candidate"] is None
    assert scopes_by_symbol["AAPL"]["status"] == "unavailable"
    assert scopes_by_symbol["AAPL"]["reason_code"] == "wheel_cash_capacity_unavailable"

    # Revalidation passes under same partial fact, and rejects on partial -> available hash transition
    hk_candidate = batches_by_id["hk-put"]["final_candidate"]
    reval_ok = revalidate_selected_wheel_put_candidate(
        cash_capacity_fact=partial_fact,
        final_candidate=hk_candidate,
        exchange_rate_converter=CurrencyConverter(ExchangeRates()),
    )
    assert reval_ok["granted_contracts"] == 1
    with pytest.raises(ValueError, match="facts changed"):
        revalidate_selected_wheel_put_candidate(
            cash_capacity_fact=clean_fact,
            final_candidate=hk_candidate,
            exchange_rate_converter=CurrencyConverter(ExchangeRates()),
        )


def test_create_wheel_put_intent_end_to_end_under_partial_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end api.create_wheel_intent -> _create_wheel_put_intent under strict single-currency isolation.

    Contaminating HKD (missing collateral basis on 0700.HK) still permits creating a US (USD) Wheel Put
    intent under `partial` isolation, whereas resolving HKD invalidates the partial identity hash and
    contaminating USD blocks creation.
    """
    from copy import deepcopy
    from tests.test_wheel_intent_regressions import _refresh_request, _scope
    from tests.test_wheel_ledger_commands import _cancel_request

    repo, request = _scope(tmp_path, monkeypatch, "put")
    real_build_context = wheel_capacity.build_context
    injected_unavail = {"mode": "hkd_contaminated"}

    def _wrapped_build_context(*args, **kwargs):
        ctx = dict(real_build_context(*args, **kwargs))
        if injected_unavail["mode"] == "hkd_contaminated":
            ctx["cash_secured_unavailable_by_symbol"] = {"0700.HK": "short_put_cash_secured_basis_missing"}
            ctx["cash_secured_unavailable_by_ccy"] = {"HKD": ["0700.HK"]}
        elif injected_unavail["mode"] == "usd_contaminated":
            ctx["cash_secured_unavailable_by_symbol"] = {"AAPL": "short_put_cash_secured_basis_missing"}
            ctx["cash_secured_unavailable_by_ccy"] = {"USD": ["AAPL"]}
        return ctx

    monkeypatch.setattr(wheel_capacity, "build_context", _wrapped_build_context)

    # 1. Under HKD contamination (partial mode), US (USD) Wheel Put intent creation succeeds end-to-end!
    partial_req = _refresh_request(repo, deepcopy(request), instant=5_000, request_id="partial-ok")
    created = api.create_wheel_intent(repo, **partial_req, apply_changes=True)
    assert created["write_applied"] is True
    assert created["status"] == "created"

    # Cancel first intent so branch is ready again.
    cancel = _cancel_request(repo, created, partial_req)
    api.cancel_wheel_intent(repo, **cancel, apply_changes=True)

    # 2. When HKD contamination resolves (partial -> available), the old partial identity hash MUST be rejected!
    injected_unavail["mode"] = "clean"
    branch_after = build_wheel_read_model(repo, "lx", 6_000, market="us")["wheel_branches"][0]
    stale_hash_req = deepcopy(partial_req)
    stale_hash_req["request_id"] = "stale-after-resolve"
    stale_hash_req["broker_order_id"] = "order-stale-after-resolve"
    stale_hash_req["as_of_ms"] = 6_000
    stale_hash_req["expected_batch_generation_hash"] = branch_after["batch_generation_hash"]
    stale_hash_req["candidate_snapshot"]["batches"][0]["final_candidate"]["batch_generation_hash"] = (
        branch_after["batch_generation_hash"]
    )
    stale_hash_req["candidate_snapshot"]["batches"] = [
        {**branch_after, "final_candidate": stale_hash_req["candidate_snapshot"]["batches"][0]["final_candidate"]}
    ]
    with pytest.raises(ValueError, match="facts changed"):
        api.create_wheel_intent(repo, **stale_hash_req, apply_changes=False)

    # 3. When USD itself is contaminated, creating the US (USD) Wheel Put intent MUST fail closed!
    injected_unavail["mode"] = "usd_contaminated"
    with pytest.raises(ValueError, match="no longer has cash capacity"):
        api.create_wheel_intent(repo, **stale_hash_req, apply_changes=False)


# ---------------------------------------------------------------------------
# 6. Brief domain normalization, 10-symbol collapse & fallback wording
# ---------------------------------------------------------------------------


def test_brief_domain_normalization_and_renderer_collapse_and_fallback() -> None:
    base_brief = {
        "schema_version": "daily_decision_brief.v1",
        "revision": 1,
        "account": "lx",
        "market": "HK",
        "market_trading_date": "2026-09-07",
        "as_of_utc": "2026-09-07T02:00:00+00:00",
        "status": "ok",
        "actionability": "live_actionable",
        "funds": {
            "as_of_utc": "2026-09-07T02:00:00+00:00",
            "cash_total_by_currency": {"USD": 100_000.0},
            "option_opening_available_by_currency": {"USD": 50_000.0},
            "available": True,
            "cash_occupancy_scope_status": "available",
            "cash_occupancy_by_currency": {
                "USD": {
                    "currency": "USD",
                    "status": "available",
                    "cash_available": 100_000.0,
                    "confirmed": 30_000.0,
                    "pending_reserved_cap": 20_000.0,
                    "total_secured": 50_000.0,
                    "conservative_available": 50_000.0,
                    "unavailable_reason": None,
                    "unavailable_symbols": {},
                }
            },
            "pending_reservations": [
                {
                    "account": "lx",
                    "symbol": f"SYM{i}",
                    "currency": "USD",
                    "origin_market": "US",
                    "origin_market_timezone": "America/New_York",
                    "reserved_cap": 1_000.0,
                    "pending_contracts": 1,
                    "reason": "terminal_evidence_partial" if i == 0 else "option_close_settlement_pending",
                    "next_check_at_local": None if i == 0 else f"2026-09-0{8 + (i % 2)}T11:30:00-04:00",
                    "next_check_at_utc": None if i == 0 else f"2026-09-0{8 + (i % 2)}T15:30:00+00:00",
                    "deadline_elapsed": False,
                }
                for i in range(10)
            ],
        },
        "actions": [],
        "candidates": {},
        "data_gaps": [],
    }
    normalized = normalize_daily_decision_brief(base_brief)
    assert normalized["funds"]["cash_occupancy_scope_status"] == "available"
    assert len(normalized["funds"]["pending_reservations"]) == 10
    assert normalized["funds"]["pending_reservations"][0]["reason"] == "terminal_evidence_partial"

    rendered = render_fixed_report(normalized)
    # Multi-symbol collapse keeps report concise (<= 3 group lines) + fallback wording + timezone prefix + real reason
    assert "部分交割证据待补齐" in rendered
    assert "待原市场交收确认" in rendered
    assert "美东 09-08 11:30" in rendered and "美东 09-09 11:30" in rendered
    assert "等 4 个标的" in rendered and "等 5 个标的" in rendered
    assert "terminal_evidence_partial" not in rendered
    assert "option_close_settlement_pending" not in rendered
    assert "T11:30:00" not in rendered

    # Absent optional fields stay absent (zero schema breakage for legacy callers)
    legacy_brief = {**base_brief, "funds": {"available": True, "cash_total_by_currency": {"USD": 100_000.0}}}
    legacy_norm = normalize_daily_decision_brief(legacy_brief)
    assert "cash_occupancy_scope_status" not in legacy_norm["funds"]

    # Invalid scope_status enum rejected
    bad_brief = {
        **base_brief,
        "funds": {**base_brief["funds"], "cash_occupancy_scope_status": "bogus_status"},
    }
    with pytest.raises(ValueError, match="cash_occupancy_scope_status"):
        normalize_daily_decision_brief(bad_brief)


# ---------------------------------------------------------------------------
# 7. Multi-account isolation (lx pending/contaminated does not affect sy)
# ---------------------------------------------------------------------------


def test_multi_account_isolation_lx_does_not_affect_sy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, start, _ = _make_pending_us_labor_day_repo(tmp_path)
    # Add a clean open short put for account `sy`
    sy_contract = ContractKey.from_values(
        broker="futu",
        account="sy",
        underlying_symbol="MSFT",
        option_type="put",
        strike=200,
        expiration_ymd="2026-10-16",
    )
    persist_trade_event_object(
        repo,
        event=TradeEvent(
            event_id="open-sy-msft",
            event_type="open",
            event_time_ms=start - 3 * 86_400_000,
            contracts=1,
            price=4.0,
            lot_id="lot-sy-msft",
            raw_payload={"side": "sell"},
            contract_key=sy_contract,
            currency="USD",
            source="futu",
            multiplier=100,
        ),
    )
    now_utc = datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc)
    _, lx_ctx = _snapshot_and_option_ctx(repo, now_utc, account="lx")
    sy_snap, sy_ctx = _snapshot_and_option_ctx(repo, now_utc, account="sy")

    # lx has 1 pending reservation; sy has 0 pending and only its own $20k MSFT put.
    assert len(lx_ctx["cash_secured_pending_reservations"]) == 1
    assert lx_ctx["cash_secured_pending_reservations"][0]["account"] == "lx"
    assert sy_ctx["cash_secured_pending_reservations"] == []
    assert sy_ctx["cash_secured_total_by_ccy"] == {"USD": 20_000.0}

    # all_accounts (account=None) in domain projection preserves each reservation's own account tag without mixing.
    all_proj = project_cash_occupancy(
        account=None,
        cash_by_currency={"USD": 200_000.0},
        cash_usable=True,
        option_ctx=lx_ctx,
    )
    assert all_proj.account is None
    assert len(all_proj.pending_reservations) == 1
    assert all_proj.pending_reservations[0]["account"] == "lx"

    # sy headroom, brief, and opening capacity are completely isolated from lx
    sy_portfolio = cash_portfolio(
        {"cash_by_currency": {"USD": 100_000.0}, "source_observed_at": now_utc.isoformat()},
        account="sy",
        evaluated_at=now_utc,
    )
    monkeypatch.setattr(headroom_query, "load_account_portfolio_context", lambda **_kw: sy_portfolio)
    monkeypatch.setattr(headroom_query, "_load_option_position_records", lambda *_a, **_kw: ([], sy_snap))
    monkeypatch.setattr(headroom_query, "build_option_positions_context", lambda *_a, **_kw: sy_ctx)

    sy_headroom = headroom_query.query_sell_put_cash(
        account="sy",
        market="富途",
        output_format="json",
        base_dir=tmp_path,
        runtime_config={},
        no_exchange_rates=True,
        write_cache=False,
    )
    assert sy_headroom["cash_occupancy_scope_status"] == "available"
    assert sy_headroom["pending_reservations"] == []
    assert sy_headroom["cash_occupancy_by_currency"]["USD"]["confirmed"] == 20_000.0
    assert sy_headroom["cash_occupancy_by_currency"]["USD"]["pending_reserved_cap"] == 0.0
    assert sy_headroom["cash_occupancy_by_currency"]["USD"]["conservative_available"] == 80_000.0

    sy_funds, sy_reliable = _build_funds(
        portfolio_context=sy_portfolio,
        option_positions_context=sy_ctx,
        data_gaps=[],
    )
    assert sy_reliable is True
    assert sy_funds["pending_reservations"] == []
    assert sy_funds["cash_occupancy_by_currency"]["USD"]["conservative_available"] == 80_000.0


# ---------------------------------------------------------------------------
# 8. Adversarial code-review regression guards (Major-1..4, Minor-1..3)
# ---------------------------------------------------------------------------


def test_major1_malformed_option_ctx_missing_by_symbol_fails_closed_even_when_unavailable_nonempty() -> None:
    """Major-1: Missing/non-dict cash_secured_by_symbol_by_ccy must NEVER fail-open in partial mode."""
    now_utc = datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc)
    converter = CurrencyConverter(ExchangeRates(usd_per_cny=1 / 7.0, cny_per_hkd=0.9))
    for malformed_opt in (
        {
            "context_status": "available",
            "decision_snapshot_status": "trusted",
            "cash_secured_unavailable_by_symbol": {"PDD": "short_put_cash_secured_basis_missing"},
            "cash_secured_unavailable_by_ccy": {"USD": ["PDD"]},
        },
        {
            "context_status": "available",
            "decision_snapshot_status": "trusted",
            "cash_secured_by_symbol_by_ccy": "CORRUPT",
            "cash_secured_unavailable_by_symbol": {"PDD": "short_put_cash_secured_basis_missing"},
            "cash_secured_unavailable_by_ccy": {"USD": ["PDD"]},
        },
    ):
        portfolio = cash_portfolio(
            {
                "cash_by_currency": {"HKD": 100_000.0, "USD": 50_000.0},
                "source_observed_at": now_utc.isoformat(),
                "option_ctx": malformed_opt,
            },
            account="lx",
            evaluated_at=now_utc,
        )
        cap = sell_put_opening_capacity(
            symbol="0700.HK",
            strike=400.0,
            multiplier=100,
            currency="HKD",
            portfolio_ctx=portfolio,
            exchange_rate_converter=converter,
        )
        assert cap["put_cash_capacity_available"] is False
        assert cap.get("max_new_contracts") in (None, 0)
        assert cap["put_cash_capacity_reason"] == "PDD:short_put_cash_secured_basis_missing"

        df = pd.DataFrame([{"symbol": "0700.HK", "strike": 400.0, "multiplier": 100, "currency": "HKD"}])
        enriched = enrich_sell_put_candidates_with_cash(
            df_labeled=df,
            symbol="0700.HK",
            portfolio_ctx=portfolio,
            exchange_rate_converter=converter,
        )
        assert int(enriched["max_new_contracts"].iloc[0]) == 0
        assert pd.isna(enriched["cash_capacity_basis"].iloc[0])
        assert enriched["cash_secured_unavailable_reason"].iloc[0] == "PDD:short_put_cash_secured_basis_missing"


def test_major2_duplicate_lot_id_conflict_marks_both_sides_unavailable() -> None:
    """Major-2: Cross-currency and cross-symbol duplicate lot_id conflicts must block BOTH sides."""
    now_dt = datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc)
    # Cross-currency conflict: AAPL/USD vs 0700.HK/HKD
    res_ccy, conflicts_ccy = build_pending_cash_reservations(
        [
            {
                "lot_id": "L1",
                "account": "lx",
                "symbol": "AAPL",
                "currency": "USD",
                "origin_market": "US",
                "expiration_ymd": "2026-09-04",
                "pending_contracts": 1,
                "reserved_cap": 10_000.0,
                "lifecycle_state": "pending_settlement",
            },
            {
                "lot_id": "L1",
                "account": "lx",
                "symbol": "0700.HK",
                "currency": "HKD",
                "origin_market": "HK",
                "expiration_ymd": "2026-09-04",
                "pending_contracts": 1,
                "reserved_cap": 20_000.0,
                "lifecycle_state": "pending_settlement",
            },
        ],
        now_utc=now_dt,
        market_day_status_fn=scheduled_market_day_status,
    )
    assert res_ccy == []
    assert conflicts_ccy == {"HKD": ["0700.HK"], "USD": ["AAPL"]}

    # Same-currency cross-symbol conflict: AAPL/USD vs PDD/USD
    res_sym, conflicts_sym = build_pending_cash_reservations(
        [
            {
                "lot_id": "L2",
                "account": "lx",
                "symbol": "AAPL",
                "currency": "USD",
                "origin_market": "US",
                "expiration_ymd": "2026-09-04",
                "pending_contracts": 1,
                "reserved_cap": 10_000.0,
                "lifecycle_state": "pending_settlement",
            },
            {
                "lot_id": "L2",
                "account": "lx",
                "symbol": "PDD",
                "currency": "USD",
                "origin_market": "US",
                "expiration_ymd": "2026-09-04",
                "pending_contracts": 1,
                "reserved_cap": 12_000.0,
                "lifecycle_state": "pending_settlement",
            },
        ],
        now_utc=now_dt,
        market_day_status_fn=scheduled_market_day_status,
    )
    assert res_sym == []
    assert conflicts_sym == {"USD": ["AAPL", "PDD"]}


@pytest.mark.parametrize("cash_usable", [False, True])
@pytest.mark.parametrize(
    "bad_opt,expected_reason",
    [
        (
            {
                "context_status": "available",
                "decision_snapshot_status": "trusted",
                "ledger": {"fail_closed": True},
                "cash_secured_unavailable_by_symbol": {},
                "cash_secured_total_by_ccy": {"USD": 10_000.0},
                "cash_secured_by_symbol_by_ccy": {"AAPL": {"USD": 10_000.0}},
            },
            "option_position_ledger_unavailable",
        ),
        (
            {
                "context_status": "unavailable",
                "decision_snapshot_status": "trusted",
                "cash_secured_unavailable_by_symbol": {},
                "cash_secured_total_by_ccy": {"USD": 10_000.0},
                "cash_secured_by_symbol_by_ccy": {"AAPL": {"USD": 10_000.0}},
            },
            "option_positions_cash_secured_context_unavailable",
        ),
    ],
)
def test_major3_headroom_global_option_failure_never_reports_reliable_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cash_usable: bool,
    bad_opt: dict,
    expected_reason: str,
) -> None:
    """Major-3: ledger.fail_closed or context_status=unavailable must mark secured usage unreliable."""
    now_utc = datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc)
    if cash_usable:
        portfolio = cash_portfolio(
            {"cash_by_currency": {"USD": 100_000.0}, "source_observed_at": now_utc.isoformat()},
            account="lx",
            evaluated_at=now_utc,
        )
    else:
        portfolio = {
            "account": "lx",
            "cash_by_currency": {},
            "cash_snapshot": {
                "status": "unavailable",
                "reason_codes": ["CASH_PROVIDER_UNAVAILABLE"],
                "evaluated_at": now_utc.isoformat(),
                "source_observed_at": None,
                "max_age_sec": 900,
            },
            "withdrawal_reserve": {"status": "available", "reason": "ok", "reserved_by_currency": {}},
        }
    monkeypatch.setattr(headroom_query, "load_account_portfolio_context", lambda **_kw: portfolio)
    monkeypatch.setattr(headroom_query, "_load_option_position_records", lambda *_a, **_kw: ([], None))
    monkeypatch.setattr(headroom_query, "build_option_positions_context", lambda *_a, **_kw: bad_opt)

    res = headroom_query.query_sell_put_cash(
        account="lx",
        market="富途",
        output_format="json",
        base_dir=tmp_path,
        runtime_config={},
        no_exchange_rates=True,
        write_cache=False,
    )
    assert res["cash_occupancy_scope_status"] == "unavailable"
    assert res["cash_secured_usage_reliable"] is False
    assert res["cash_secured_unavailable_reason"] == expected_reason
    assert res["cash_secured_total_by_ccy"] == {}
    assert "cash_secured_total_by_ccy" not in res["assessment"]["supported_claims"]


def test_major4_wheel_put_partial_third_currency_deficit_stale_or_missing_fx_marks_unavailable() -> None:
    """Major-4: Missing or stale FX for uncontaminated third-currency deficit marks Wheel Put scope unavailable."""
    now_utc = datetime(2026, 9, 7, 2, 0, 0, tzinfo=timezone.utc)
    portfolio = cash_portfolio(
        {
            "cash_by_currency": {"HKD": 22_000.0, "USD": 4_000.0, "CNY": -15_000.0},
            "source_observed_at": now_utc.isoformat(),
        },
        account="lx",
        evaluated_at=now_utc,
    )
    partial_opt = {
        "context_status": "available",
        "decision_snapshot_status": "trusted",
        "as_of_utc": now_utc.isoformat(),
        "cash_secured_total_by_ccy": {},
        "cash_secured_by_symbol_by_ccy": {},
        "cash_secured_unavailable_by_symbol": {"NVDA": "short_put_cash_secured_basis_missing"},
        "cash_secured_unavailable_by_ccy": {"USD": ["NVDA"]},
    }
    branch = {
        "account": "lx",
        "symbol": "0700.HK",
        "wheel_branch_id": "hk-put",
        "direction": "put",
        "lifecycle_status": "active",
        "phase": "ready",
        "currency": "HKD",
        "remaining_contracts": 1,
        "principal_anchor": 20_020,
        "batch_generation_hash": "a" * 64,
        "projection_hash": "b" * 64,
        "active_intent_reservations": [],
    }
    model = {"account": "lx", "wheel_branches": [branch]}
    scan = {
        "scope_results": [
            {"wheel_branch_id": "hk-put", "symbol": "0700.HK", "status": "completed", "reason_code": None}
        ],
        "raw_candidates": {
            "hk-put": [
                {
                    "candidate_id": "cand-hk-1",
                    "symbol": "0700.HK",
                    "currency": "HKD",
                    "strike": 99.0,
                    "multiplier": 100,
                    "contracts": 1,
                    "accepted": True,
                    "cash_reservation_currency": "HKD",
                    "cash_reservation_amount": 9_900.0,
                }
            ]
        },
        "capacity_claims": [
            {
                "claim_id": "wheel:put:hk-put",
                "wheel_branch_id": "hk-put",
                "account": "lx",
                "symbol": "0700.HK",
                "currency": "HKD",
                "strike": 99.0,
                "multiplier": 100,
                "requested_contracts": 1,
            }
        ],
    }
    stale_fx = {
        "pairs": {
            "HKDCNY": {"rate": 0.9, "quality": "stale", "reason": "fx_quote_stale"},
        }
    }
    for fx_snap in ({}, stale_fx):
        fact = build_shared_cash_capacity_fact(
            account="lx",
            portfolio_context=portfolio,
            option_context=partial_opt,
            wheel_read_model=model,
            fx_snapshot=fx_snap,
        )
        finalized = finalize_wheel_put_capacity(
            account="lx",
            wheel_read_model=model,
            wheel_scan=scan,
            opening_put_candidates=[],
            cash_capacity_fact=fact,
            exchange_rate_converter=CurrencyConverter(ExchangeRates()),
        )
        assert finalized["allocations"][0]["granted_contracts"] == 0
        assert finalized["batches"][0]["candidate_status"] == "unavailable"
        assert finalized["batches"][0]["reason_code"] == "wheel_cash_capacity_unavailable"
        assert finalized["batches"][0]["raw_candidates"] == []
        assert finalized["scope_results"][0]["status"] == "unavailable"
        assert finalized["scope_results"][0]["reason_code"] == "wheel_cash_capacity_unavailable"


def test_minor1_minor2_minor3_malformed_maps_deadline_recompute_and_bot_dedupe() -> None:
    """Minor-1: malformed maps fail closed; Minor-2: recompute deadline_elapsed; Minor-3: Bot elapsed copy."""
    # Minor-1: non-Mapping / empty currency key -> global fail-closed
    for bad_fields in (
        {"cash_secured_total_by_ccy": "CORRUPT"},
        {"cash_secured_total_by_ccy": {"": 50_000.0}},
        {"cash_secured_by_symbol_by_ccy": "CORRUPT"},
        {"cash_secured_pending_by_symbol_by_ccy": "CORRUPT"},
        {"cash_secured_pending_by_symbol_by_ccy": {"PDD": {"": 1_000.0}}},
    ):
        proj = project_cash_occupancy(
            account="lx",
            cash_by_currency={"USD": 100_000.0},
            cash_usable=True,
            option_ctx={
                "context_status": "available",
                "decision_snapshot_status": "trusted",
                "cash_secured_unavailable_by_symbol": {},
                "cash_secured_unavailable_by_ccy": {},
                **bad_fields,
            },
        )
        assert proj.scope_status == "unavailable"
        assert proj.global_unavailable_reason == "option_positions_cash_secured_context_unavailable"

    # Minor-2: pre-populated reservation with next_check_at_utc recomputes deadline_elapsed using now_utc
    later_utc = datetime(2026, 9, 8, 16, 0, 0, tzinfo=timezone.utc)
    proj_elapsed = project_cash_occupancy(
        account="lx",
        cash_by_currency={"USD": 100_000.0},
        cash_usable=True,
        now_utc=later_utc,
        option_ctx={
            "context_status": "available",
            "decision_snapshot_status": "trusted",
            "cash_secured_total_by_ccy": {"USD": 20_000.0},
            "cash_secured_pending_by_symbol_by_ccy": {"PDD": {"USD": 20_000.0}},
            "cash_secured_unavailable_by_symbol": {},
            "cash_secured_unavailable_by_ccy": {},
            "cash_secured_pending_reservations": [
                {
                    "account": "lx",
                    "symbol": "PDD",
                    "currency": "USD",
                    "origin_market": "US",
                    "origin_market_timezone": "America/New_York",
                    "reserved_cap": 20_000.0,
                    "pending_contracts": 2,
                    "reason": "option_close_settlement_pending",
                    "next_check_at_utc": "2026-09-08T15:30:00+00:00",
                    "next_check_at_local": "2026-09-08T11:30:00-04:00",
                    "deadline_elapsed": False,
                }
            ],
        },
    )
    assert proj_elapsed.pending_reservations[0]["deadline_elapsed"] is True

    # Minor-3: Bot elapsed line does not duplicate "已过复核门槛"
    bot_text = _render_cash_headroom(
        {
            "account": "lx",
            "cash_occupancy_scope_status": "available",
            "cash_occupancy_by_currency": proj_elapsed.to_dict()["by_currency"],
            "pending_reservations": [
                {
                    **proj_elapsed.pending_reservations[0],
                    "reason": "settlement_evidence_deadline_elapsed",
                }
            ],
        },
        {},
    )
    assert "已过复核门槛，仍保守保留至确认" in bot_text
    assert bot_text.count("已过复核门槛") == 1
