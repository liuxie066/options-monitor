"""Canonical time-basis conventions for option yield vs volatility calculations.

- Yield annualization and discount rates use calendar days / 365.0.
- Realized volatility and expected move horizons use trading sessions / 252.0
  whenever trading-session counts are available, falling back explicitly to
  calendar days / 365.0 only when session counts are absent.
"""

from __future__ import annotations

CALENDAR_DAYS_PER_YEAR = 365.0
TRADING_DAYS_PER_YEAR = 252.0

TIME_BASIS_TRADING_SESSIONS_252 = "trading_sessions_252"
TIME_BASIS_CALENDAR_FALLBACK_365 = "calendar_fallback_365"


def expected_move_horizon_years(
    *,
    dte: int | float,
    remaining_trading_sessions: int | None = None,
) -> tuple[float | None, str | None]:
    """Return ``(horizon_years, time_basis)`` for expected-move calculation."""
    if remaining_trading_sessions is not None and int(remaining_trading_sessions) > 0:
        return (
            float(int(remaining_trading_sessions)) / TRADING_DAYS_PER_YEAR,
            TIME_BASIS_TRADING_SESSIONS_252,
        )
    if float(dte) > 0:
        return (float(dte) / CALENDAR_DAYS_PER_YEAR, TIME_BASIS_CALENDAR_FALLBACK_365)
    return None, None
