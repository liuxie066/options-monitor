from __future__ import annotations

from datetime import date, timedelta
import math

import pytest

from domain.domain.vol_estimators import (
    evaluate_vol_regime_diagnostics,
    parkinson_rv,
    rolling_20d_rv_cone,
    yang_zhang_rv,
)
from src.application.daily_decision_brief_renderer import _candidate_metric_details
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
                "status": "ready",
                "has_event": False,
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
    assert "跨财报事件溢价提示" in joined
    assert "↳ 同标的无财报备选：US.NVDA261113P98000" in joined
    assert "日内振幅偏高" in joined
    assert "近 120 个交易日样本分位（不足 1 年" in joined
    assert "近 1 年" not in joined
