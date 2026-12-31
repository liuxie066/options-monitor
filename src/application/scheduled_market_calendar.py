"""Bundled scheduled market holiday and half-day calendar lookup for HK and US."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
import hashlib
import json
from pathlib import Path
from typing import Any, Literal, Mapping
from zoneinfo import ZoneInfo


MarketDayStatus = Literal["regular", "half_day", "closed"]
SCHEDULED_NEXT_YEAR_CALENDAR_SCHEMA = "om.scheduled-next-year-calendar.v1"

_TIMEZONE_TO_MARKET: dict[str, str] = {
    "Asia/Hong_Kong": "HK",
    "America/New_York": "US",
}

_MARKET_TO_TIMEZONE: dict[str, str] = {
    "HK": "Asia/Hong_Kong",
    "US": "America/New_York",
}

_HALF_DAY_CLOSE_TIME: dict[str, time] = {
    "HK": time(12, 0),
    "US": time(13, 0),
}

# Single source of truth for SHA256-pinned reviewed next-year schedules shared by
# short_vol_metrics (RV) and cross-year closed-market calendar resolution.
REVIEWED_SCHEDULED_CALENDARS: dict[tuple[str, int], tuple[Path, str, str]] = {
    ("HK", 2027): (
        Path(__file__).with_name("hkex_hk_securities_2027.json"),
        "e463ac66d3805e33180a0286dc392e2f3fa49c5c08b899106314828b39de20e2",
        "hkex_scheduled_securities",
    ),
    ("US", 2027): (
        Path(__file__).with_name("us_equities_2027.json"),
        "e9015474bb3d792ceaa982d6a3cb039e3d529200116f32a228ba50847a3e8d4c",
        "nyse_scheduled_equities_broker_nasdaq_applicability",
    ),
}

_UNPINNED_CALENDAR_FILES: dict[tuple[str, int], Path] = {
    ("HK", 2026): Path(__file__).with_name("hkex_hk_securities_2026.json"),
    ("US", 2026): Path(__file__).with_name("us_equities_2026.json"),
}


@dataclass(frozen=True)
class ScheduledMarketCalendar:
    market: str
    year: int
    weekend_closed: frozenset[int]
    closed_dates: frozenset[date]
    half_days: frozenset[date]


@dataclass(frozen=True)
class ReviewedScheduledCalendar:
    market: str
    year: int
    source: str
    dataset_version: str
    dataset_hash: str
    coverage_start: date
    coverage_end: date
    weekend_closed: frozenset[int]
    closed_dates: frozenset[date]
    half_days: frozenset[date]
    sessions: dict[date, str]
    session_types: dict[date, str]
    first_open_date: date
    first_open_utc: str
    source_document: dict[str, Any]
    input_hash: str
    raw_payload: dict[str, Any]


def canonical_calendar_hash(value: Any) -> str:
    canonical = json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def market_code_for_timezone(tz_name: str | None) -> str | None:
    """Resolve a scheduled market code from a canonical IANA timezone name."""
    return _TIMEZONE_TO_MARKET.get(str(tz_name or "").strip())


def half_day_close_time(market: str | None) -> time | None:
    """Return the market-local regular-session early close time for a half-day."""
    if not market:
        return None
    return _HALF_DAY_CLOSE_TIME.get(str(market).strip().upper())


def _parse_calendar_payload(
    payload: Any,
    *,
    market_code: str,
    year: int,
    label: str,
) -> tuple[date, date, frozenset[int], frozenset[date], frozenset[date]]:
    if not isinstance(payload, dict):
        raise ValueError(f"scheduled market calendar must be a JSON object: {label}")
    if str(payload.get("market") or "").strip().upper() != market_code:
        raise ValueError(f"scheduled market calendar market mismatch: {label}")
    start = date.fromisoformat(str(payload["coverage_start"]))
    end = date.fromisoformat(str(payload["coverage_end"]))
    if start != date(year, 1, 1) or end != date(year, 12, 31):
        raise ValueError(f"scheduled market calendar year coverage mismatch: {label}")
    weekend_closed = frozenset(int(day) for day in payload["weekend_closed"])
    closed_dates = frozenset(date.fromisoformat(str(item)) for item in payload["closed_dates"])
    half_days = frozenset(date.fromisoformat(str(item)) for item in payload["half_days"])
    if any(not start <= day <= end for day in closed_dates | half_days):
        raise ValueError(f"scheduled market calendar date outside year coverage: {label}")
    if closed_dates & half_days:
        raise ValueError(f"scheduled market calendar has date in both closed_dates and half_days: {label}")
    return start, end, weekend_closed, closed_dates, half_days


def load_reviewed_scheduled_calendar(market: str, year: int) -> ReviewedScheduledCalendar | None:
    """Load and SHA256-verify a pinned reviewed scheduled market calendar."""
    market_code = str(market or "").strip().upper()
    if type(year) is not int:
        year = int(year)
    entry = REVIEWED_SCHEDULED_CALENDARS.get((market_code, year))
    if entry is None:
        return None
    path, expected_hash, source = entry
    payload = json.loads(path.read_text(encoding="utf-8"))
    if canonical_calendar_hash(payload) != expected_hash:
        raise ValueError("scheduled calendar source snapshot integrity mismatch")
    start, end, weekend_closed, closed_dates, half_days = _parse_calendar_payload(
        payload,
        market_code=market_code,
        year=year,
        label=path.name,
    )
    dataset_version = payload.get("dataset_version")
    source_document = payload.get("source")
    tz_name = _MARKET_TO_TIMEZONE.get(market_code)
    if (
        not isinstance(dataset_version, str)
        or not dataset_version.strip()
        or not isinstance(source_document, dict)
        or tz_name is None
        or str(payload.get("timezone") or "").strip() != tz_name
    ):
        raise ValueError("scheduled calendar metadata invalid")
    sessions: dict[date, str] = {}
    session_types: dict[date, str] = {}
    cursor = start
    while cursor <= end:
        if cursor.weekday() not in weekend_closed and cursor not in closed_dates:
            if cursor in half_days:
                sessions[cursor] = "HALF"
                session_types[cursor] = "MORNING"
            else:
                sessions[cursor] = "WHOLE"
                session_types[cursor] = "WHOLE"
        cursor += timedelta(days=1)
    if not sessions:
        raise ValueError("scheduled calendar has no trading sessions")
    first_open_date = min(session_types)
    first_open_utc = (
        datetime.combine(first_open_date, time(9, 30), ZoneInfo(tz_name))
        .astimezone(timezone.utc)
        .isoformat()
    )
    return ReviewedScheduledCalendar(
        market=market_code,
        year=year,
        source=source,
        dataset_version=dataset_version.strip(),
        dataset_hash=expected_hash,
        coverage_start=start,
        coverage_end=end,
        weekend_closed=weekend_closed,
        closed_dates=closed_dates,
        half_days=half_days,
        sessions=sessions,
        session_types=session_types,
        first_open_date=first_open_date,
        first_open_utc=first_open_utc,
        source_document=deepcopy(source_document),
        input_hash=canonical_calendar_hash([[day.isoformat(), kind] for day, kind in sessions.items()]),
        raw_payload=deepcopy(payload),
    )


def reviewed_scheduled_dataset_payload(market: str, year: int) -> dict[str, Any] | None:
    """Return a deepcopy of the SHA256-verified official payload for a reviewed year."""
    reviewed = load_reviewed_scheduled_calendar(market, year)
    if reviewed is None:
        return None
    return deepcopy(reviewed.raw_payload)


def build_scheduled_next_year_calendar(
    *,
    market: str,
    year: int,
    request_start: date,
    request_end: date,
) -> dict[str, Any] | None:
    """Build a verifiable reviewed next-year calendar payload for an empty native response."""
    reviewed = load_reviewed_scheduled_calendar(market, year)
    if reviewed is None:
        return None
    if request_start != reviewed.coverage_start or not request_start <= request_end <= reviewed.coverage_end:
        raise ValueError("scheduled_next_year_request_range_invalid")
    sessions = {
        day.isoformat(): kind
        for day, kind in reviewed.session_types.items()
        if request_start <= day <= request_end
    }
    return {
        "schema_version": SCHEDULED_NEXT_YEAR_CALENDAR_SCHEMA,
        "market": reviewed.market,
        "year": reviewed.year,
        "source": reviewed.source,
        "dataset_version": reviewed.dataset_version,
        "dataset_hash": reviewed.dataset_hash,
        "dataset_payload": deepcopy(reviewed.raw_payload),
        "coverage_start": reviewed.coverage_start.isoformat(),
        "coverage_end": reviewed.coverage_end.isoformat(),
        "request_start": request_start.isoformat(),
        "request_end": request_end.isoformat(),
        "first_open_date": reviewed.first_open_date.isoformat(),
        "first_open_utc": reviewed.first_open_utc,
        "sessions": sessions,
        "sessions_sha256": canonical_calendar_hash(sessions),
        "future_opend_status": "empty",
    }


def native_future_rows_agree_with_reviewed_schedule(
    *,
    market: str,
    year: int,
    rows: list[Mapping[str, Any]],
    request_start: date,
    request_end: date,
) -> bool:
    """Require exact full-range trading-day set and session-type match for reviewed years."""
    reviewed = load_reviewed_scheduled_calendar(market, year)
    if reviewed is None:
        return True
    if not reviewed.coverage_start <= request_start <= request_end <= reviewed.coverage_end:
        return False
    expected = {
        day.isoformat(): kind
        for day, kind in reviewed.session_types.items()
        if request_start <= day <= request_end
    }
    observed: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            return False
        raw_day = row.get("time") or row.get("date") or row.get("trade_date")
        if not isinstance(raw_day, str):
            return False
        try:
            day = date.fromisoformat(raw_day)
        except ValueError:
            return False
        if day.isoformat() != raw_day or not request_start <= day <= request_end:
            return False
        raw_kind = row.get("trade_date_type")
        if not isinstance(raw_kind, str):
            return False
        kind = raw_kind.strip().upper()
        if kind not in {"WHOLE", "MORNING", "AFTERNOON"}:
            return False
        if reviewed.market == "US" and kind == "AFTERNOON":
            return False
        if raw_day in observed:
            return False
        observed[raw_day] = kind
    return observed == expected


@lru_cache(maxsize=16)
def load_scheduled_market_calendar(market: str, year: int) -> ScheduledMarketCalendar | None:
    """Load and validate a bundled scheduled market calendar if covered."""
    market_code = str(market or "").strip().upper()
    year_int = int(year)
    if (market_code, year_int) in REVIEWED_SCHEDULED_CALENDARS:
        reviewed = load_reviewed_scheduled_calendar(market_code, year_int)
        if reviewed is None:
            return None
        return ScheduledMarketCalendar(
            market=reviewed.market,
            year=reviewed.year,
            weekend_closed=reviewed.weekend_closed,
            closed_dates=reviewed.closed_dates,
            half_days=reviewed.half_days,
        )
    path = _UNPINNED_CALENDAR_FILES.get((market_code, year_int))
    if path is None:
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    _, _, weekend_closed, closed_dates, half_days = _parse_calendar_payload(
        payload,
        market_code=market_code,
        year=year_int,
        label=path.name,
    )
    return ScheduledMarketCalendar(
        market=market_code,
        year=year_int,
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
    "REVIEWED_SCHEDULED_CALENDARS",
    "ReviewedScheduledCalendar",
    "SCHEDULED_NEXT_YEAR_CALENDAR_SCHEMA",
    "ScheduledMarketCalendar",
    "build_scheduled_next_year_calendar",
    "canonical_calendar_hash",
    "half_day_close_time",
    "load_reviewed_scheduled_calendar",
    "load_scheduled_market_calendar",
    "market_code_for_timezone",
    "native_future_rows_agree_with_reviewed_schedule",
    "reviewed_scheduled_dataset_payload",
    "scheduled_market_day_status",
]
