"""Bundled scheduled market holiday and half-day calendar lookup for HK and US."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time
from functools import lru_cache
import json
from pathlib import Path
from typing import Literal


MarketDayStatus = Literal["regular", "half_day", "closed"]

_TIMEZONE_TO_MARKET: dict[str, str] = {
    "Asia/Hong_Kong": "HK",
    "America/New_York": "US",
}

_HALF_DAY_CLOSE_TIME: dict[str, time] = {
    "HK": time(12, 0),
    "US": time(13, 0),
}

_CALENDAR_FILES: dict[tuple[str, int], Path] = {
    ("HK", 2026): Path(__file__).with_name("hkex_hk_securities_2026.json"),
    ("HK", 2027): Path(__file__).with_name("hkex_hk_securities_2027.json"),
    ("US", 2026): Path(__file__).with_name("us_equities_2026.json"),
    ("US", 2027): Path(__file__).with_name("us_equities_2027.json"),
}


@dataclass(frozen=True)
class ScheduledMarketCalendar:
    market: str
    year: int
    weekend_closed: frozenset[int]
    closed_dates: frozenset[date]
    half_days: frozenset[date]


def market_code_for_timezone(tz_name: str | None) -> str | None:
    """Resolve a scheduled market code from a canonical IANA timezone name."""
    return _TIMEZONE_TO_MARKET.get(str(tz_name or "").strip())


def half_day_close_time(market: str | None) -> time | None:
    """Return the market-local regular-session early close time for a half-day."""
    if not market:
        return None
    return _HALF_DAY_CLOSE_TIME.get(str(market).strip().upper())


@lru_cache(maxsize=16)
def load_scheduled_market_calendar(market: str, year: int) -> ScheduledMarketCalendar | None:
    """Load and validate a bundled scheduled market calendar if covered."""
    market_code = str(market or "").strip().upper()
    path = _CALENDAR_FILES.get((market_code, int(year)))
    if path is None:
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"scheduled market calendar must be a JSON object: {path.name}")
    if str(payload.get("market") or "").strip().upper() != market_code:
        raise ValueError(f"scheduled market calendar market mismatch: {path.name}")
    start = date.fromisoformat(str(payload["coverage_start"]))
    end = date.fromisoformat(str(payload["coverage_end"]))
    if start != date(year, 1, 1) or end != date(year, 12, 31):
        raise ValueError(f"scheduled market calendar year coverage mismatch: {path.name}")
    weekend_closed = frozenset(int(day) for day in payload["weekend_closed"])
    closed_dates = frozenset(date.fromisoformat(str(item)) for item in payload["closed_dates"])
    half_days = frozenset(date.fromisoformat(str(item)) for item in payload["half_days"])
    if closed_dates & half_days:
        raise ValueError(f"scheduled market calendar has date in both closed_dates and half_days: {path.name}")
    return ScheduledMarketCalendar(
        market=market_code,
        year=int(year),
        weekend_closed=weekend_closed,
        closed_dates=closed_dates,
        half_days=half_days,
    )


def scheduled_market_day_status(market: str | None, market_date: date) -> MarketDayStatus:
    """Return 'closed', 'half_day', or 'regular' for one market-local date.

    Uncovered future years fall back to weekday='regular' without extrapolating
    future exchange holidays; ad-hoc or uncovered closures are handled by the
    tick prefetch fallback layer.
    """
    if market_date.weekday() >= 5:
        return "closed"
    if not market:
        return "regular"
    calendar = load_scheduled_market_calendar(str(market).strip().upper(), market_date.year)
    if calendar is None:
        return "regular"
    if market_date.weekday() in calendar.weekend_closed or market_date in calendar.closed_dates:
        return "closed"
    if market_date in calendar.half_days:
        return "half_day"
    return "regular"


__all__ = [
    "MarketDayStatus",
    "ScheduledMarketCalendar",
    "half_day_close_time",
    "load_scheduled_market_calendar",
    "market_code_for_timezone",
    "scheduled_market_day_status",
]
