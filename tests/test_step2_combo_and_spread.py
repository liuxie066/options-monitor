from __future__ import annotations

from datetime import datetime, timezone

import pytest

from domain.domain.engine.candidate_engine import calculate_opening_candidate_metrics
from domain.domain.engine.cc_lp import compute_cc_lp_metrics
from domain.domain.engine.combo_yield import ComboYieldLeg, compute_csp_lc_metrics
from domain.domain.time_conventions import (
    CALENDAR_DAYS_PER_YEAR,
    TRADING_DAYS_PER_YEAR,
    expected_move_horizon_years,
)
from src.application.daily_decision_brief_renderer import _candidate_metric_details
from src.application.sell_put_call_helper import _build_pair_row


def _opening_row(**overrides):
    now = datetime(2026, 12, 2, 15, 31, 0, tzinfo=timezone.utc)
    row = {
        "symbol": "NVDA",
        "market": "US",
        "currency": "USD",
        "option_type": "put",
        "contract_symbol": "US.NVDA261218P100000",
        "expiration": "2026-12-18",
        "dte": 30,
        "strike": 100.0,
        "spot": 120.0,
        "bid": 2.0,
        "ask": 2.2,
        "price_tick": 0.01,
        "multiplier": 100,
        "chain_multiplier": 100,
        "snapshot_multiplier": 100,
        "implied_volatility": 0.40,
        "term_matched_rv": 0.30,
        "term_matched_rv_status": "ok",
        "underlier_observation_status": "ready",
        "opening_contract_status": "ready",
        "option_standard_type": "STANDARD",
        "stock_owner": "US.NVDA",
        "spot_observed_at_utc": "2026-12-02T15:30:00+00:00",
        "snapshot_received_at_utc": "2026-12-02T15:30:10+00:00",
    }
    row.update(overrides)
    return row, now


def test_half_spread_cost_and_brief_wide_spread_warning_only_above_20pct() -> None:
    row_narrow, now = _opening_row(bid=2.0, ask=2.2)
    narrow = calculate_opening_candidate_metrics(row_narrow, mode="put", cny_per_currency_unit=7.2, now_utc=now)
    assert narrow["half_spread_cost"] == pytest.approx(10.0)
    assert narrow["half_spread_cost_cny"] == pytest.approx(72.0)

    narrow_lines = _candidate_metric_details(
        {
            "metrics": {
                "spread_ratio": narrow["spread_ratio"],
                "half_spread_cost": narrow["half_spread_cost"],
                "currency": "USD",
                "net_income": narrow["net_income"],
                "annualized_return": narrow["annualized_net_return_on_cash_basis"],
            }
        },
        family="sell_put",
        market="US",
    )
    assert all("盘口偏宽" not in line for line in narrow_lines)

    row_wide, now = _opening_row(bid=1.5, ask=2.1)  # mid=1.8, spread=0.6, spread_ratio=0.3333
    wide = calculate_opening_candidate_metrics(row_wide, mode="put", cny_per_currency_unit=7.2, now_utc=now)
    assert wide["spread_ratio"] > 0.20
    assert wide["half_spread_cost"] == pytest.approx(30.0)

    wide_lines = _candidate_metric_details(
        {
            "metrics": {
                "spread_ratio": wide["spread_ratio"],
                "half_spread_cost": wide["half_spread_cost"],
                "currency": "USD",
                "net_income": wide["net_income"],
                "annualized_return": wide["annualized_net_return_on_cash_basis"],
            }
        },
        family="sell_put",
        market="US",
    )
    assert any("盘口偏宽" in line and "半价差" in line for line in wide_lines)


def test_time_conventions_trading_252_vs_calendar_365() -> None:
    horizon, basis = expected_move_horizon_years(dte=30, remaining_trading_sessions=21)
    assert basis == "trading_sessions_252"
    assert horizon == pytest.approx(21.0 / TRADING_DAYS_PER_YEAR)

    fallback_h, fallback_b = expected_move_horizon_years(dte=30, remaining_trading_sessions=None)
    assert fallback_b == "calendar_fallback_365"
    assert fallback_h == pytest.approx(30.0 / CALENDAR_DAYS_PER_YEAR)


def test_combo_yield_symmetric_scenario_includes_put_downside_and_adapter_chain() -> None:
    put_leg = ComboYieldLeg(
        symbol="NVDA",
        contract_symbol="NVDA261218P95000",
        option_type="put",
        expiration="2026-12-18",
        dte=30,
        strike=95.0,
        spot=100.0,
        bid=4.0,
        ask=4.2,
        mid=4.1,
        multiplier=100.0,
        currency="USD",
        implied_volatility=0.45,
        spread_ratio=0.05,
        remaining_trading_sessions=21,
    )
    call_leg = ComboYieldLeg(
        symbol="NVDA",
        contract_symbol="NVDA261218C110000",
        option_type="call",
        expiration="2026-12-18",
        dte=30,
        strike=110.0,
        spot=100.0,
        bid=1.8,
        ask=2.0,
        mid=1.9,
        multiplier=100.0,
        currency="USD",
        implied_volatility=0.45,
        spread_ratio=0.10,
        remaining_trading_sessions=21,
    )
    metrics = compute_csp_lc_metrics(
        put_leg=put_leg,
        call_leg=call_leg,
        put_sell_fee=2.5,
        call_buy_fee=2.5,
        expected_move_iv=0.45,
        remaining_trading_sessions=21,
    )
    assert metrics.expected_move_time_basis == "trading_sessions_252"
    assert metrics.downside_pnl_at_2_sigma is not None and metrics.downside_pnl_at_2_sigma < 0.0
    assert metrics.scenario_score is not None and metrics.upside_only_scenario_score is not None
    assert metrics.scenario_score < metrics.upside_only_scenario_score
    assert metrics.risk_tags["call_leg_role"] == "participation_call"
    assert metrics.risk_tags["put_leg_role"] == "funding_put"

    pair_row = _build_pair_row(
        put_leg=put_leg,
        call_leg=call_leg,
        expected_move_iv=0.45,
        min_combo_notional_floor=1.0,
        enhancement_cfg={},
        sell_put_cfg={},
    )
    assert pair_row["expected_move_time_basis"] == "trading_sessions_252"
    assert pair_row["upside_only_scenario_score"] > pair_row["scenario_score"]
    assert pair_row["downside_pnl_at_2_sigma"] < 0.0
    assert pair_row["risk_tags"]["call_leg_role"] == "participation_call"


def test_cc_lp_metrics_carries_protective_leg_risk_tags() -> None:
    call_leg = ComboYieldLeg(
        symbol="NVDA",
        contract_symbol="NVDA261218C110000",
        option_type="call",
        expiration="2026-12-18",
        dte=30,
        strike=110.0,
        spot=100.0,
        bid=4.0,
        ask=4.2,
        mid=4.1,
        multiplier=100.0,
        currency="USD",
        implied_volatility=0.40,
        delta=0.25,
    )
    put_leg = ComboYieldLeg(
        symbol="NVDA",
        contract_symbol="NVDA261218P90000",
        option_type="put",
        expiration="2026-12-18",
        dte=30,
        strike=90.0,
        spot=100.0,
        bid=1.8,
        ask=2.0,
        mid=1.9,
        multiplier=100.0,
        currency="USD",
        implied_volatility=0.40,
        delta=-0.20,
    )
    metrics = compute_cc_lp_metrics(
        call_leg=call_leg,
        put_leg=put_leg,
        call_sell_fee=2.5,
        put_buy_fee=2.5,
        covered_notional=10000.0,
    )
    assert metrics.risk_tags["protective_leg_role"] == "long_put"
    assert metrics.risk_tags["single_leg_unwind_prohibited"] is True
