"""Shared RMB quote-session policy for current capacity and historical booking."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
MARKET_HOURS_SOURCE = "https://www.chinamoney.com.cn/chinese/mgwhcphjy/"
HOLIDAY_SOURCE_2026 = "https://big5.www.gov.cn/gate/big5/www.gov.cn/zhengce/zhengceku/202511/content_7047091.htm"
HOLIDAY_SOURCE_2027 = "https://www.gov.cn/zhengce/content/202611/content_7085101.htm"
CALENDAR_EVIDENCE: dict[str, Any] = {
    "years": [2026, 2027],
    "market_hours_source": MARKET_HOURS_SOURCE,
    "holiday_sources": {
        "2026": HOLIDAY_SOURCE_2026,
        "2027": HOLIDAY_SOURCE_2027,
    },
}
_LEGACY_CALENDAR_EVIDENCE_2026: dict[str, Any] = {
    "year": 2026,
    "market_hours_source": MARKET_HOURS_SOURCE,
    "holiday_source": HOLIDAY_SOURCE_2026,
}
# CFETS weekends stay closed, including government make-up working days.
_HOLIDAYS_BY_YEAR: dict[int, tuple[tuple[date, date], ...]] = {
    2026: (
        (date(2026, 1, 1), date(2026, 1, 3)),
        (date(2026, 2, 15), date(2026, 2, 23)),
        (date(2026, 4, 4), date(2026, 4, 6)),
        (date(2026, 5, 1), date(2026, 5, 5)),
        (date(2026, 6, 19), date(2026, 6, 21)),
        (date(2026, 9, 25), date(2026, 9, 27)),
        (date(2026, 10, 1), date(2026, 10, 7)),
    ),
    2027: (
        (date(2027, 1, 1), date(2027, 1, 3)),
        (date(2027, 2, 5), date(2027, 2, 13)),
        (date(2027, 4, 3), date(2027, 4, 5)),
        (date(2027, 5, 1), date(2027, 5, 5)),
        (date(2027, 6, 9), date(2027, 6, 9)),
        (date(2027, 9, 15), date(2027, 9, 15)),
        (date(2027, 10, 1), date(2027, 10, 7)),
    ),
}


def _is_aware_datetime(value: Any) -> bool:
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def calendar_evidence() -> dict[str, Any]:
    return deepcopy(CALENDAR_EVIDENCE)


def is_valid_calendar_evidence(
    evidence: Any,
    *,
    quoted: datetime | None = None,
    at: datetime | None = None,
) -> bool:
    if evidence == CALENDAR_EVIDENCE:
        return True
    if evidence == _LEGACY_CALENDAR_EVIDENCE_2026:
        return (
            _is_aware_datetime(quoted)
            and _is_aware_datetime(at)
            and quoted.astimezone(SHANGHAI).year == 2026
            and at.astimezone(SHANGHAI).year == 2026
        )
    return False


def _market_day(day: date) -> bool | None:
    holidays = _HOLIDAYS_BY_YEAR.get(day.year)
    if holidays is None:
        return None
    return day.weekday() < 5 and not any(start <= day <= end for start, end in holidays)


def quote_session_start(at: datetime) -> datetime | None:
    if not _is_aware_datetime(at):
        return None
    local = at.astimezone(SHANGHAI)
    if local.year not in _HOLIDAYS_BY_YEAR:
        return None
    for day in (local.date(), local.date() - timedelta(days=1)):
        if _market_day(day) is not True:
            continue
        start = datetime.combine(day, time(9, 30), SHANGHAI)
        if start <= local < start + timedelta(hours=17, minutes=30):
            return start
    return None


def _last_session_start(at: datetime) -> datetime | None:
    local = at.astimezone(SHANGHAI)
    day = local.date()
    while (market_day := _market_day(day)) is not None:
        if market_day:
            start = datetime.combine(day, time(9, 30), SHANGHAI)
            if start <= local:
                return start
        day -= timedelta(days=1)
    return None


def quote_quality(quoted: datetime | None, *, at: datetime) -> tuple[str, str]:
    """Evaluate the original quote at a consumption/event instant, without I/O."""
    if (
        not _is_aware_datetime(quoted)
        or not _is_aware_datetime(at)
        or quoted > at
        or quoted.astimezone(SHANGHAI).year not in _HOLIDAYS_BY_YEAR
        or at.astimezone(SHANGHAI).year not in _HOLIDAYS_BY_YEAR
    ):
        return "unavailable", "calendar_or_timestamp_unknown"
    session = quote_session_start(quoted)
    latest = _last_session_start(at)
    if session is None or latest is None or session != latest:
        return "unavailable", "trading_session_gap"
    if quote_session_start(at) == latest:
        return ("fresh", "ok") if at - quoted <= timedelta(hours=24) else ("unavailable", "stale_quote")
    day = (latest + timedelta(days=1)).date()
    has_full_closure = False
    while day <= at.astimezone(SHANGHAI).date():
        market_day = _market_day(day)
        if market_day is None:
            return "unavailable", "calendar_unknown"
        has_full_closure |= not market_day
        day += timedelta(days=1)
    if has_full_closure:
        return "holiday_carried", "verified_market_closure"
    return ("fresh", "ok") if at - quoted <= timedelta(hours=24) else ("unavailable", "stale_quote")
