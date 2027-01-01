from __future__ import annotations

from datetime import date, timedelta
import math

import pytest

from domain.domain.vol_estimators import (
    evaluate_atm_iv_direction,
    evaluate_rv_direction,
    evaluate_rv_jump_contamination,
    evaluate_vol_regime_diagnostics,
    extract_reference_atm_iv,
    parkinson_rv,
    rolling_20d_rv_cone,
    synthesize_vol_regime_state,
    yang_zhang_rv,
)
from src.application.daily_decision_brief_renderer import (
    _candidate_metric_details,
    _candidate_vol_status_line,
    render_fixed_report_card_blocks,
    render_fixed_report_text,
)
from src.application.daily_decision_brief_service import _attach_non_earnings_alternatives


def _synthetic_history(n_sessions: int, *, intraday_amp: float = 0.01, close_step: float = 0.005) -> list[dict]:
    start = date(2025, 1, 2)
    rows: list[dict] = []
    px = 100.0
    for i in range(n_sessions):
        day = start + timedelta(days=i)
        sign = 1.0 if i % 2 == 0 else -1.0
        # Vary step slightly so rolling RV series has dispersion
        step = close_step * (1.0 + 0.5 * math.sin(i / 7.0))
        open_px = px
        close_px = max(1.0, px * math.exp(sign * step))
        high_px = max(open_px, close_px) * (1.0 + intraday_amp)
        low_px = min(open_px, close_px) * (1.0 - intraday_amp)
        rows.append(
            {
                "date": day.isoformat(),
                "open": round(open_px, 6),
                "high": round(high_px, 6),
                "low": round(low_px, 6),
                "close": round(close_px, 6),
            }
        )
        px = close_px
    return rows


@pytest.mark.parametrize(
    "rolling_obs,expected_status,has_252d,has_observed",
    [
        (59, "unavailable", False, False),
        (60, "partial", False, True),
        (251, "partial", False, True),
        (252, "complete", True, True),
    ],
)
def test_rolling_20d_rv_cone_exact_boundaries_59_60_251_252(
    rolling_obs: int,
    expected_status: str,
    has_252d: bool,
    has_observed: bool,
) -> None:
    # 1 rolling 20d RV point requires 21 closes; k rolling points require k + 20 closes.
    rows = _synthetic_history(rolling_obs + 20)
    cone = rolling_20d_rv_cone(rows)
    assert cone["rv_cone_status"] == expected_status
    assert cone["cone_sample_count"] == rolling_obs
    assert (cone["rv_percentile_252d"] is not None) is has_252d
    assert (cone["rv_percentile_observed"] is not None) is has_observed
    if expected_status == "unavailable":
        assert cone["rv_cone_reason"] == "insufficient_cone_history"
    else:
        assert cone["cone_start_date"] is not None
        assert cone["cone_end_date"] is not None


def test_parkinson_yang_zhang_intraday_underestimation_and_missing_ohlc_graceful() -> None:
    # Quiet closes, huge intraday high/low swings -> YZ >> C2C (> 1.30x)
    wide_intraday = _synthetic_history(90, intraday_amp=0.04, close_step=0.002)
    p = parkinson_rv(wide_intraday)
    yz = yang_zhang_rv(wide_intraday)
    assert p is not None and p > 0
    assert yz is not None and yz > 0
    diag = evaluate_vol_regime_diagnostics(history_rows=wide_intraday, reference_c2c_rv=0.08)
    assert diag["ohlc_rv_status"] == "ok"
    assert diag["intraday_vol_underestimation_alert"] is True
    assert diag["rv_cone_status"] == "partial"

    # Missing OHLC (close-only legacy rows) -> OHLC unavailable, cone STILL computed cleanly
    close_only = [{"date": r["date"], "close": r["close"]} for r in wide_intraday]
    diag_close_only = evaluate_vol_regime_diagnostics(history_rows=close_only, reference_c2c_rv=0.08)
    assert diag_close_only["ohlc_rv_status"] == "unavailable"
    assert diag_close_only["ohlc_rv_parkinson"] is None
    assert diag_close_only["ohlc_rv_yang_zhang"] is None
    assert diag_close_only["rv_cone_status"] == "partial"


def test_daily_brief_cross_earnings_alternative_and_partial_cone_copy() -> None:
    candidates = [
        {
            "symbol": "NVDA",
            "contract_symbol": "US.NVDA261218P100000",
            "expiration": "2026-12-18",
            "strike": 100.0,
            "metrics": {
                "dte": 40,
                "annualized_return": 0.32,
                "net_income": 350.0,
                "currency": "USD",
                "intraday_vol_underestimation_alert": True,
                "low_vol_cone_alert": True,
                "rv_cone_status": "partial",
                "cone_sample_count": 120,
                "rv_percentile_observed": 0.10,
                "rv_percentile_252d": None,
            },
            "event_risk": {
                "status": "ready",
                "has_event": True,
                "nonblocking_events": [{"earnings_date": "2026-11-20"}],
            },
        },
        {
            "symbol": "NVDA",
            "contract_symbol": "US.NVDA261113P98000",
            "expiration": "2026-11-13",
            "strike": 98.0,
            "metrics": {
                "dte": 18,
                "annualized_return": 0.26,
                "net_income": 140.0,
                "currency": "USD",
            },
            "event_risk": {
                "user_state": "confirmed_none",
                "reliable": True,
                "coverage": {
                    "earnings": "complete",
                    "earnings_hard": "complete",
                    "earnings_soft": "complete",
                },
                "events": [],
                "nonblocking_events": [],
                "blocking_events": [],
            },
        },
    ]
    _attach_non_earnings_alternatives(candidates)
    alt = candidates[0].get("non_earnings_alternative")
    assert alt is not None
    assert alt["contract_symbol"] == "US.NVDA261113P98000"

    lines = _candidate_metric_details(candidates[0], family="sell_put", market="US")
    joined = "\n".join(lines)
    assert "跨财报事件溢价提示（2026-11-20）" in joined
    assert "↳ 同标的无财报备选：US.NVDA261113P98000" in joined
    assert "日内振幅偏高" in joined
    assert "近 120 个交易日样本分位（不足 1 年" in joined
    assert "近 1 年" not in joined


def _history_from_returns(returns: list[float], *, start: date = date(2026, 1, 2)) -> list[dict]:
    rows: list[dict] = [{"date": start.isoformat(), "close": 100.0}]
    px = 100.0
    for idx, r in enumerate(returns, start=1):
        px = px * math.exp(r)
        rows.append({"date": (start + timedelta(days=idx)).isoformat(), "close": round(px, 6)})
    return rows


def test_rv_direction_expanding_falling_stable_and_insufficient_and_single_pass_iter() -> None:
    # Expanding: 45 quiet days, then 15 volatile days with the last 5 surging further.
    exp_returns = [0.004 if i % 2 == 0 else -0.004 for i in range(45)]
    exp_returns += [0.014 if i % 2 == 0 else -0.014 for i in range(10)]
    exp_returns += [0.032 if i % 2 == 0 else -0.032 for i in range(5)]
    exp_rows = _history_from_returns(exp_returns)
    exp_diag = evaluate_rv_direction(exp_rows)
    assert exp_diag["rv_direction_status"] == "expanding"
    assert exp_diag["rv_20_60_ratio"] is not None and exp_diag["rv_20_60_ratio"] >= 1.15
    assert exp_diag["rv_20_5d_delta"] is not None and exp_diag["rv_20_5d_delta"] > 0

    # Single-pass iterator into evaluate_vol_regime_diagnostics must still populate rv_direction_status.
    iter_diag = evaluate_vol_regime_diagnostics(history_rows=iter(exp_rows))
    assert iter_diag["rv_direction_status"] == "expanding"
    assert iter_diag["rv_20_60_ratio"] == exp_diag["rv_20_60_ratio"]

    # Falling from elevated regime: 40 quiet days, 20 very volatile days, then 5 calm days.
    # 5 days ago rv_20 covered 20 volatile days; today rv_20 covers 15 volatile + 5 calm days.
    fall_returns = [0.005 if i % 2 == 0 else -0.005 for i in range(40)]
    fall_returns += [0.035 if i % 2 == 0 else -0.035 for i in range(20)]
    fall_returns += [0.003 if i % 2 == 0 else -0.003 for i in range(5)]
    fall_diag = evaluate_rv_direction(_history_from_returns(fall_returns))
    assert fall_diag["rv_direction_status"] == "falling"
    assert fall_diag["rv_20_5d_delta"] is not None and fall_diag["rv_20_5d_delta"] < 0

    # Stable uniform returns (exact Bessel ddof=1 ratio sqrt((20/19)/(60/59)) ~= 1.017393).
    stable_returns = [0.010 if i % 2 == 0 else -0.010 for i in range(65)]
    stable_diag = evaluate_rv_direction(_history_from_returns(stable_returns))
    assert stable_diag["rv_direction_status"] == "stable"
    assert stable_diag["rv_20_60_ratio"] == pytest.approx(math.sqrt((20 / 19) / (60 / 59)), abs=1e-4)

    # Insufficient history (<25 returns and 25..59 returns).
    short_diag = evaluate_rv_direction(_history_from_returns(stable_returns[:20]))
    assert short_diag["rv_direction_status"] == "insufficient_history"
    assert short_diag["rv_direction_reason"] == "insufficient_rv_20_slope_history"

    mid_diag = evaluate_rv_direction(_history_from_returns(stable_returns[:40]))
    assert mid_diag["rv_direction_status"] == "insufficient_history"
    assert mid_diag["rv_direction_reason"] == "insufficient_rv_60_history"
    assert mid_diag["rv_20_5d_delta"] is not None


def test_extract_reference_atm_iv_deterministic_delta_pair_and_strike_fallback() -> None:
    rows = [
        # Invalid bid/ask rejected
        {
            "contract_symbol": "US.NVDA261218P100000",
            "option_type": "put",
            "expiration": "2026-12-18",
            "dte": 30,
            "strike": 100.0,
            "spot": 100.0,
            "bid": 0.0,
            "ask": 2.0,
            "implied_volatility": 0.99,
            "delta": -0.50,
            "opening_contract_status": "ready",
        },
        # Valid ATM put & call pair near |delta|=0.50 in 14..60 DTE
        {
            "contract_symbol": "US.NVDA261218P100000",
            "option_type": "put",
            "expiration": "2026-12-18",
            "dte": 32,
            "strike": 100.0,
            "spot": 100.2,
            "bid": 4.2,
            "ask": 4.4,
            "implied_volatility": 0.44,
            "delta": -0.49,
            "opening_contract_status": "ready",
        },
        {
            "contract_symbol": "US.NVDA261218C100000",
            "option_type": "call",
            "expiration": "2026-12-18",
            "dte": 32,
            "strike": 100.0,
            "spot": 100.2,
            "bid": 4.5,
            "ask": 4.7,
            "implied_volatility": 0.46,
            "delta": 0.51,
            "opening_contract_status": "ready",
        },
        # Out-of-window DTE ignored when target window has valid contracts
        {
            "contract_symbol": "US.NVDA270618P100000",
            "option_type": "put",
            "expiration": "2027-06-18",
            "dte": 180,
            "strike": 100.0,
            "spot": 100.2,
            "bid": 12.0,
            "ask": 12.5,
            "implied_volatility": 0.55,
            "delta": -0.50,
            "opening_contract_status": "ready",
        },
    ]
    extracted = extract_reference_atm_iv(rows, spot=100.2)
    assert extracted is not None
    assert extracted["selection_method"] == "delta_atm_pair_mean"
    assert extracted["atm_iv"] == pytest.approx(0.45, abs=1e-6)
    assert extracted["reference_dte"] == 32
    assert extracted["reference_strike"] == 100.0
    assert extracted["reference_delta"] == pytest.approx(0.49, abs=1e-6)

    # Strike fallback when delta is unavailable
    no_delta_rows = [
        {
            "contract_symbol": "US.NVDA261218P95000",
            "option_type": "put",
            "expiration": "2026-12-18",
            "dte": 28,
            "strike": 95.0,
            "spot": 100.0,
            "bid": 2.0,
            "ask": 2.2,
            "implied_volatility": 0.42,
            "delta": None,
        },
        {
            "contract_symbol": "US.NVDA261218P100000",
            "option_type": "put",
            "expiration": "2026-12-18",
            "dte": 28,
            "strike": 100.0,
            "spot": 100.0,
            "bid": 4.0,
            "ask": 4.2,
            "implied_volatility": 0.47,
            "delta": None,
        },
    ]
    fallback = extract_reference_atm_iv(no_delta_rows, spot=100.0)
    assert fallback is not None
    assert fallback["selection_method"] == "strike_nearest_spot"
    assert fallback["atm_iv"] == pytest.approx(0.47, abs=1e-6)
    assert fallback["reference_delta"] is None


def test_atm_iv_direction_cold_start_expanding_falling_from_high_and_no_lookahead() -> None:
    # Cold start (<3 sessions) -> explicit insufficient_history
    cold = evaluate_atm_iv_direction(
        [
            {"trading_date": "2026-12-21", "atm_iv": 0.40},
            {"trading_date": "2026-12-22", "atm_iv": 0.52},
        ]
    )
    assert cold["iv_direction_status"] == "insufficient_history"
    assert cold["iv_history_sessions"] == 2

    # Expanding
    expanding = evaluate_atm_iv_direction(
        [
            {"trading_date": "2026-12-18", "atm_iv": 0.35},
            {"trading_date": "2026-12-21", "atm_iv": 0.40},
            {"trading_date": "2026-12-22", "atm_iv": 0.46},
            {"trading_date": "2026-12-23", "atm_iv": 0.50},
        ]
    )
    assert expanding["iv_direction_status"] == "expanding"

    # Falling from high (peaked then turned down >= 5% and >= 1.5%pt)
    turn_down_obs = [
        {"trading_date": "2026-12-17", "atm_iv": 0.40},
        {"trading_date": "2026-12-18", "atm_iv": 0.52},
        {"trading_date": "2026-12-21", "atm_iv": 0.58},
        {"trading_date": "2026-12-22", "atm_iv": 0.54},
        {"trading_date": "2026-12-23", "atm_iv": 0.50},
    ]
    turn_down = evaluate_atm_iv_direction(turn_down_obs)
    assert turn_down["iv_direction_status"] == "falling_from_high"
    assert turn_down["atm_iv_drawdown_from_peak_rel"] < -0.05

    # Historical replay cutoff (as_of_date=2026-12-21) must not see 2026-12-22/23!
    replay_at_peak = evaluate_atm_iv_direction(turn_down_obs, as_of_date="2026-12-21")
    assert replay_at_peak["iv_history_sessions"] == 3
    assert replay_at_peak["iv_direction_status"] == "expanding"
    assert replay_at_peak["atm_iv_latest"] == pytest.approx(0.58, abs=1e-6)


def test_synthesize_vol_regime_state_combinations() -> None:
    assert synthesize_vol_regime_state(
        rv_direction={"rv_direction_status": "stable", "rv_20_60_ratio": 1.0},
        iv_direction={"iv_direction_status": "expanding"},
    )["vol_direction_status"] == "expanding"

    assert synthesize_vol_regime_state(
        rv_direction={"rv_direction_status": "expanding", "rv_20_60_ratio": 1.25},
        iv_direction={"iv_direction_status": "insufficient_history"},
    ) == {
        "vol_direction_status": "expanding",
        "vol_direction_basis": "rv_only_iv_cold_start",
    }

    assert synthesize_vol_regime_state(
        rv_direction={"rv_direction_status": "stable", "rv_20_60_ratio": 1.02},
        iv_direction={"iv_direction_status": "insufficient_history"},
    )["vol_direction_status"] == "insufficient_history"

    assert synthesize_vol_regime_state(
        rv_direction={"rv_direction_status": "stable", "rv_20_60_ratio": 1.02},
        iv_direction={"iv_direction_status": "stable"},
    )["vol_direction_status"] == "stable"

    assert synthesize_vol_regime_state(
        rv_direction={"rv_direction_status": "falling", "rv_20_60_ratio": 1.18},
        iv_direction={"iv_direction_status": "insufficient_history"},
    ) == {
        "vol_direction_status": "falling_from_high",
        "vol_direction_basis": "rv_only_iv_cold_start",
    }


def test_rv_jump_contamination_detection_and_zero_cleaned_guard() -> None:
    # Smooth returns -> not contaminated
    smooth = [0.012 if i % 2 == 0 else -0.012 for i in range(20)]
    dates = [(date(2026, 11, 2) + timedelta(days=i)).isoformat() for i in range(20)]
    clean = evaluate_rv_jump_contamination(smooth, return_dates=dates)
    assert clean["rv_jump_contaminated"] is False
    assert clean["rv_jump_max_var_share"] is not None and clean["rv_jump_max_var_share"] < 0.35

    # Single earnings gap day (-15%) dominating 20-session window -> contaminated
    jumpy = list(smooth)
    jumpy[10] = -0.15
    contaminated = evaluate_rv_jump_contamination(jumpy, return_dates=dates)
    assert contaminated["rv_jump_contaminated"] is True
    assert contaminated["rv_jump_max_var_share"] > 0.70
    assert contaminated["rv_jump_inflation_ratio"] > 1.80
    assert contaminated["rv_jump_peak_date"] == dates[10]
    assert contaminated["rv_jump_peak_return"] == pytest.approx(-0.15, abs=1e-6)

    # Constant non-zero returns plus one jump -> cleaned_rv normalized to 0.0, ratio None, finite outputs
    constant_plus_jump = [0.001] * 19 + [-0.10]
    edge = evaluate_rv_jump_contamination(constant_plus_jump, return_dates=dates)
    assert edge["rv_jump_contaminated"] is True
    assert edge["rv_jump_cleaned_rv"] == 0.0
    assert edge["rv_jump_inflation_ratio"] is None


def test_renderer_card_a_single_line_quiet_when_stable_and_exact_earnings_dates() -> None:
    # Stable & clean -> quiet (0 added lines)
    assert _candidate_vol_status_line({"vol_direction_status": "stable", "rv_jump_contaminated": False}) is None
    assert _candidate_vol_status_line({}) is None

    # Expanding + jump contamination -> strictly 1 combined line
    combined = _candidate_vol_status_line(
        {
            "vol_direction_status": "expanding",
            "vol_direction_basis": "iv_expanding",
            "rv_jump_contaminated": True,
            "rv_jump_cleaned_rv": 0.24,
        }
    )
    assert combined is not None
    assert "\n" not in combined
    assert combined.startswith("📊 波动率状态：")
    assert "波动率扩张（谨防接飞刀）" in combined
    assert "RV含单日跳空污染（去跳空≈24.0%）" in combined

    # Cold start insufficient history
    cold_line = _candidate_vol_status_line(
        {
            "vol_direction_status": "insufficient_history",
            "rv_direction_status": "stable",
            "iv_history_sessions": 2,
        }
    )
    assert cold_line == "📊 波动率状态：方向样本不足（IV仅2日）"

    # Cross-earnings dates rendering: exact multiple dates + JSON "[]" non-false-positive
    cand_multi = {
        "symbol": "NVDA",
        "metrics": {
            "dte": 40,
            "vol_direction_status": "falling_from_high",
            "rv_jump_contaminated": False,
        },
        "event_risk": {
            "earnings_nonblocking_event_dates": "2026-11-20,2027-02-18",
            "nonblocking_events": "[]",
        },
    }
    details = _candidate_metric_details(cand_multi, family="sell_put", market="US")
    assert any("📅 跨财报事件溢价提示（2026-11-20、2027-02-18）" in line for line in details)
    vol_lines = [line for line in details if line.startswith("📊 波动率状态：")]
    assert vol_lines == ["📊 波动率状态：高位拐头回落"]

    # JSON "[]" string alone must not trigger false cross-earnings warning
    cand_empty_json = {
        "symbol": "NVDA",
        "metrics": {"dte": 30, "vol_direction_status": "stable", "rv_jump_contaminated": False},
        "event_risk": {"nonblocking_events": "[]", "earnings_nonblocking_events": "[]"},
    }
    empty_details = _candidate_metric_details(cand_empty_json, family="sell_put", market="US")
    assert not any("跨财报事件溢价提示" in line for line in empty_details)
    assert not any("波动率状态" in line for line in empty_details)

    # Fixed report card & text channels surface the same single structured vol_status line
    brief = {
        "schema_version": "daily_decision_brief.v1",
        "account": "sim",
        "market": "US",
        "market_date": "2026-12-23",
        "generated_at_utc": "2026-12-23T15:00:00+00:00",
        "data_as_of_utc": "2026-12-23T15:00:00+00:00",
        "valid_until_utc": "2026-12-23T21:00:00+00:00",
        "status": "ready",
        "actionability": "live_actionable",
        "run_id": "run-vol-1",
        "candidates": {
            "sell_put": [
                {
                    "candidate_id": "cand-1",
                    "rank": 1,
                    "symbol": "NVDA",
                    "option_type": "put",
                    "contract_symbol": "US.NVDA270122P120000",
                    "expiration": "2027-01-22",
                    "strike": 120.0,
                    "metrics": {
                        "sell_limit": 3.5,
                        "period_net_return_on_cash_basis": 0.025,
                        "annualized_net_return_on_cash_basis": 0.30,
                        "net_income": 345.0,
                        "delta": -0.25,
                        "dte": 30,
                        "currency": "USD",
                        "vol_direction_status": "expanding",
                        "rv_jump_contaminated": True,
                        "rv_jump_cleaned_rv": 0.25,
                    },
                    "capacity": {"contracts_available": 1},
                    "event_risk": {"user_state": "confirmed_none", "reliable": True},
                }
            ],
            "covered_call": [],
        },
        "positions": [],
        "actions": [],
        "events": [],
        "data_gaps": [],
    }
    blocks = render_fixed_report_card_blocks(brief)
    card_text = "\n\n".join(blocks)
    plain_text = render_fixed_report_text(brief)
    expected_line = "📊 波动率状态：波动率扩张（谨防接飞刀） · RV含单日跳空污染（去跳空≈25.0%）"
    assert card_text.count(expected_line) == 1
    assert plain_text.count(expected_line) == 1
