from __future__ import annotations

from datetime import datetime, timezone

import pytest

from domain.domain.engine.candidate_engine import calculate_opening_candidate_metrics
from domain.domain.time_conventions import (
    CALENDAR_DAYS_PER_YEAR,
    TRADING_DAYS_PER_YEAR,
    expected_move_horizon_years,
)
from src.application.daily_decision_brief_renderer import _candidate_metric_details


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
