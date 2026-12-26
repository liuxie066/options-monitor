from __future__ import annotations

from datetime import date, datetime, timezone, tzinfo
import json
from zoneinfo import ZoneInfo

import pytest

from domain.domain import fx_quote_policy as policy


_CN = ZoneInfo("Asia/Shanghai")


class _NullOffsetTZ(tzinfo):
    def utcoffset(self, dt: datetime | None):
        return None

    def dst(self, dt: datetime | None):
        return None

    def tzname(self, dt: datetime | None) -> str:
        return "NULL"


def _cn(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=_CN)


@pytest.mark.parametrize(
    "quoted,carried_at,reopen_at,holiday_day",
    [
        pytest.param(_cn(2026, 2, 13, 15, 0), _cn(2026, 2, 24, 9, 29), _cn(2026, 2, 24, 9, 30), _cn(2026, 2, 18, 12, 0), id="2026-spring-festival"),
        pytest.param(_cn(2026, 4, 3, 15, 0), _cn(2026, 4, 7, 9, 29), _cn(2026, 4, 7, 9, 30), _cn(2026, 4, 6, 12, 0), id="2026-qingming"),
        pytest.param(_cn(2026, 4, 30, 15, 0), _cn(2026, 5, 6, 9, 29), _cn(2026, 5, 6, 9, 30), _cn(2026, 5, 4, 12, 0), id="2026-labor-day"),
        pytest.param(_cn(2026, 6, 18, 15, 0), _cn(2026, 6, 22, 9, 29), _cn(2026, 6, 22, 9, 30), _cn(2026, 6, 19, 12, 0), id="2026-dragon-boat"),
        pytest.param(_cn(2026, 9, 24, 15, 0), _cn(2026, 9, 28, 9, 29), _cn(2026, 9, 28, 9, 30), _cn(2026, 9, 25, 12, 0), id="2026-mid-autumn"),
        pytest.param(_cn(2026, 9, 30, 15, 0), _cn(2026, 10, 8, 9, 29), _cn(2026, 10, 8, 9, 30), _cn(2026, 10, 5, 12, 0), id="2026-national-day"),
    ],
)
def test_2026_holidays_regression(
    quoted: datetime, carried_at: datetime, reopen_at: datetime, holiday_day: datetime
) -> None:
    assert policy.quote_session_start(holiday_day) is None
    assert policy.quote_quality(quoted, at=holiday_day) == ("holiday_carried", "verified_market_closure")
    assert policy.quote_quality(quoted, at=carried_at) == ("holiday_carried", "verified_market_closure")
    assert policy.quote_quality(quoted, at=reopen_at) == ("unavailable", "trading_session_gap")


def test_2026_new_year_and_makeup_weekends_and_regular_weekday_regression() -> None:
    for closed_day in (
        date(2026, 1, 1),
        date(2026, 1, 2),
        date(2026, 1, 3),
        date(2026, 1, 4),
        date(2026, 2, 14),
        date(2026, 2, 28),
        date(2026, 5, 9),
        date(2026, 9, 20),
        date(2026, 10, 10),
    ):
        assert policy._market_day(closed_day) is False
        assert policy.quote_session_start(_cn(closed_day.year, closed_day.month, closed_day.day, 12, 0)) is None

    # 2026-01-01 ~ 2026-01-02 has no prior known 2025 session and stays fail-closed.
    assert policy.quote_quality(_cn(2026, 1, 1, 10, 0), at=_cn(2026, 1, 2, 10, 0)) == (
        "unavailable",
        "trading_session_gap",
    )
    # Regular 2026 weekday overnight stays fresh until 09:29 and gaps at 09:30.
    quoted = _cn(2026, 9, 28, 15, 0)
    assert policy.quote_quality(quoted, at=_cn(2026, 9, 29, 3, 30)) == ("fresh", "ok")
    assert policy.quote_quality(quoted, at=_cn(2026, 9, 29, 9, 29)) == ("fresh", "ok")
    assert policy.quote_quality(quoted, at=_cn(2026, 9, 29, 9, 30)) == ("unavailable", "trading_session_gap")


@pytest.mark.parametrize(
    "quoted,mid_holiday,pre_reopen,reopen_at",
    [
        pytest.param(_cn(2026, 12, 31, 15, 0), _cn(2027, 1, 1, 10, 0), _cn(2027, 1, 4, 9, 29), _cn(2027, 1, 4, 9, 30), id="2027-new-year"),
        pytest.param(_cn(2027, 2, 4, 15, 0), _cn(2027, 2, 10, 12, 0), _cn(2027, 2, 15, 9, 29), _cn(2027, 2, 15, 9, 30), id="2027-spring-festival-10d"),
        pytest.param(_cn(2027, 4, 2, 15, 0), _cn(2027, 4, 5, 12, 0), _cn(2027, 4, 6, 9, 29), _cn(2027, 4, 6, 9, 30), id="2027-qingming"),
        pytest.param(_cn(2027, 4, 30, 15, 0), _cn(2027, 5, 3, 12, 0), _cn(2027, 5, 6, 9, 29), _cn(2027, 5, 6, 9, 30), id="2027-labor-day"),
        pytest.param(_cn(2027, 6, 8, 15, 0), _cn(2027, 6, 9, 12, 0), _cn(2027, 6, 10, 9, 29), _cn(2027, 6, 10, 9, 30), id="2027-dragon-boat"),
        pytest.param(_cn(2027, 9, 14, 15, 0), _cn(2027, 9, 15, 12, 0), _cn(2027, 9, 16, 9, 29), _cn(2027, 9, 16, 9, 30), id="2027-mid-autumn"),
        pytest.param(_cn(2027, 9, 30, 15, 0), _cn(2027, 10, 5, 12, 0), _cn(2027, 10, 8, 9, 29), _cn(2027, 10, 8, 9, 30), id="2027-national-day"),
    ],
)
def test_2027_all_seven_official_holidays(
    quoted: datetime, mid_holiday: datetime, pre_reopen: datetime, reopen_at: datetime
) -> None:
    assert policy.quote_session_start(mid_holiday) is None
    assert policy.quote_quality(quoted, at=mid_holiday) == ("holiday_carried", "verified_market_closure")
    assert policy.quote_quality(quoted, at=pre_reopen) == ("holiday_carried", "verified_market_closure")
    assert policy.quote_quality(quoted, at=reopen_at) == ("unavailable", "trading_session_gap")


@pytest.mark.parametrize(
    "prior_quote,makeup_day,monday_pre_open,monday_open",
    [
        pytest.param(_cn(2027, 1, 29, 15, 0), date(2027, 1, 31), _cn(2027, 2, 1, 9, 29), _cn(2027, 2, 1, 9, 30), id="2027-01-31-sun-pre-cny"),
        pytest.param(_cn(2027, 2, 4, 15, 0), date(2027, 2, 14), _cn(2027, 2, 15, 9, 29), _cn(2027, 2, 15, 9, 30), id="2027-02-14-sun-post-cny"),
        pytest.param(_cn(2027, 5, 7, 15, 0), date(2027, 5, 8), _cn(2027, 5, 10, 9, 29), _cn(2027, 5, 10, 9, 30), id="2027-05-08-sat-labor"),
        pytest.param(_cn(2027, 9, 24, 15, 0), date(2027, 9, 26), _cn(2027, 9, 27, 9, 29), _cn(2027, 9, 27, 9, 30), id="2027-09-26-sun-pre-national"),
        pytest.param(_cn(2027, 10, 8, 15, 0), date(2027, 10, 9), _cn(2027, 10, 11, 9, 29), _cn(2027, 10, 11, 9, 30), id="2027-10-09-sat-post-national"),
    ],
)
def test_2027_all_five_makeup_working_weekends_stay_closed_for_cfets(
    prior_quote: datetime, makeup_day: date, monday_pre_open: datetime, monday_open: datetime
) -> None:
    assert makeup_day.weekday() >= 5
    assert policy._market_day(makeup_day) is False
    makeup_noon = _cn(makeup_day.year, makeup_day.month, makeup_day.day, 12, 0)
    assert policy.quote_session_start(makeup_noon) is None
    assert policy.quote_quality(prior_quote, at=makeup_noon) == ("holiday_carried", "verified_market_closure")
    assert policy.quote_quality(prior_quote, at=monday_pre_open) == ("holiday_carried", "verified_market_closure")
    assert policy.quote_quality(prior_quote, at=monday_open) == ("unavailable", "trading_session_gap")


def test_2027_regular_weekday_and_weekend_boundaries() -> None:
    weekday_quote = _cn(2027, 3, 10, 15, 0)
    assert policy.quote_quality(weekday_quote, at=_cn(2027, 3, 10, 23, 0)) == ("fresh", "ok")
    assert policy.quote_quality(weekday_quote, at=_cn(2027, 3, 11, 3, 30)) == ("fresh", "ok")
    assert policy.quote_quality(weekday_quote, at=_cn(2027, 3, 11, 9, 29)) == ("fresh", "ok")
    assert policy.quote_quality(weekday_quote, at=_cn(2027, 3, 11, 9, 30)) == ("unavailable", "trading_session_gap")

    friday_night_quote = _cn(2027, 3, 12, 23, 0)
    assert policy.quote_quality(friday_night_quote, at=_cn(2027, 3, 13, 2, 59)) == ("fresh", "ok")
    assert policy.quote_quality(friday_night_quote, at=_cn(2027, 3, 13, 3, 0)) == (
        "holiday_carried",
        "verified_market_closure",
    )
    assert policy.quote_quality(friday_night_quote, at=_cn(2027, 3, 15, 9, 29)) == (
        "holiday_carried",
        "verified_market_closure",
    )
    assert policy.quote_quality(friday_night_quote, at=_cn(2027, 3, 15, 9, 30)) == (
        "unavailable",
        "trading_session_gap",
    )


def test_cross_year_2026_to_2027_midnight_session_and_lookback() -> None:
    dec31_night = _cn(2026, 12, 31, 23, 0)
    jan01_0100 = _cn(2027, 1, 1, 1, 0)
    assert policy.quote_session_start(dec31_night) == _cn(2026, 12, 31, 9, 30)
    assert policy.quote_session_start(jan01_0100) == _cn(2026, 12, 31, 9, 30)
    assert policy.quote_session_start(_cn(2027, 1, 1, 3, 0)) is None

    # Night session crossing midnight stays fresh until 03:00 (including UTC equivalent timestamps).
    assert policy.quote_quality(dec31_night, at=jan01_0100) == ("fresh", "ok")
    assert policy.quote_quality(
        datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc),
        at=datetime(2026, 12, 31, 17, 0, tzinfo=timezone.utc),
    ) == ("fresh", "ok")

    # Quote emitted after midnight inside 2026-12-31 night session carries across New Year holiday.
    assert policy.quote_quality(jan01_0100, at=_cn(2027, 1, 1, 2, 30)) == ("fresh", "ok")
    assert policy.quote_quality(jan01_0100, at=_cn(2027, 1, 4, 9, 29)) == (
        "holiday_carried",
        "verified_market_closure",
    )
    assert policy.quote_quality(jan01_0100, at=_cn(2027, 1, 4, 9, 30)) == ("unavailable", "trading_session_gap")

    # Daytime 2026-12-31 quote carries from 2027-01-01 03:00 through 2027-01-04 09:29; 2027-01-04 new quote is fresh.
    dec31_day = _cn(2026, 12, 31, 15, 0)
    assert policy.quote_quality(dec31_day, at=_cn(2027, 1, 1, 3, 0)) == ("holiday_carried", "verified_market_closure")
    assert policy.quote_quality(dec31_day, at=_cn(2027, 1, 4, 9, 29)) == ("holiday_carried", "verified_market_closure")
    assert policy.quote_quality(dec31_day, at=_cn(2027, 1, 4, 9, 30)) == ("unavailable", "trading_session_gap")
    assert policy.quote_quality(_cn(2027, 1, 4, 9, 45), at=_cn(2027, 1, 4, 10, 0)) == ("fresh", "ok")


def test_2025_and_2028_plus_strict_fail_closed() -> None:
    assert policy._market_day(date(2025, 12, 31)) is None
    assert policy._market_day(date(2028, 1, 1)) is None

    assert policy.quote_session_start(_cn(2025, 12, 31, 23, 0)) is None
    assert policy.quote_session_start(_cn(2026, 1, 1, 1, 0)) is None
    assert policy.quote_session_start(_cn(2027, 12, 31, 23, 59)) == _cn(2027, 12, 31, 9, 30)
    assert policy.quote_session_start(_cn(2028, 1, 1, 1, 0)) is None

    for quoted, at in (
        (_cn(2025, 12, 31, 15, 0), _cn(2025, 12, 31, 16, 0)),
        # Tightened from baseline trading_session_gap to calendar_or_timestamp_unknown when quoted year is unsupported.
        (_cn(2025, 12, 31, 23, 0), _cn(2026, 1, 1, 1, 0)),
        (_cn(2025, 12, 31, 15, 0), _cn(2026, 1, 1, 10, 0)),
        (_cn(2027, 12, 31, 23, 0), _cn(2028, 1, 1, 0, 0)),
        (_cn(2027, 12, 31, 23, 0), _cn(2028, 1, 1, 1, 0)),
        (_cn(2027, 12, 31, 23, 0), datetime(2027, 12, 31, 16, 0, tzinfo=timezone.utc)),
        (_cn(2027, 12, 31, 15, 0), _cn(2028, 1, 3, 10, 0)),
        (_cn(2028, 1, 4, 10, 0), _cn(2028, 1, 4, 10, 5)),
    ):
        assert policy.quote_quality(quoted, at=at) == ("unavailable", "calendar_or_timestamp_unknown")

    # Last second of 2027 in Shanghai (2027-12-31T15:59:59Z) remains valid.
    assert policy.quote_quality(
        _cn(2027, 12, 31, 15, 0),
        at=datetime(2027, 12, 31, 15, 59, 59, tzinfo=timezone.utc),
    ) == ("fresh", "ok")


def test_invalid_or_naive_timestamps_fail_closed() -> None:
    naive = datetime(2027, 3, 10, 12, 0)
    null_tz = datetime(2027, 3, 10, 12, 0, tzinfo=_NullOffsetTZ())
    aware = _cn(2027, 3, 10, 12, 0)

    assert policy.quote_session_start(naive) is None
    assert policy.quote_session_start(null_tz) is None
    assert policy.quote_quality(None, at=aware) == ("unavailable", "calendar_or_timestamp_unknown")
    assert policy.quote_quality(naive, at=aware) == ("unavailable", "calendar_or_timestamp_unknown")
    assert policy.quote_quality(aware, at=naive) == ("unavailable", "calendar_or_timestamp_unknown")
    assert policy.quote_quality(null_tz, at=aware) == ("unavailable", "calendar_or_timestamp_unknown")
    assert policy.quote_quality(aware, at=null_tz) == ("unavailable", "calendar_or_timestamp_unknown")
    assert policy.quote_quality(_cn(2027, 3, 10, 12, 1), at=aware) == (
        "unavailable",
        "calendar_or_timestamp_unknown",
    )


def test_calendar_evidence_roundtrip_deepcopy_and_legacy_validation() -> None:
    assert policy.CALENDAR_EVIDENCE == {
        "years": [2026, 2027],
        "market_hours_source": policy.MARKET_HOURS_SOURCE,
        "holiday_sources": {
            "2026": policy.HOLIDAY_SOURCE_2026,
            "2027": policy.HOLIDAY_SOURCE_2027,
        },
    }
    assert json.loads(json.dumps(policy.CALENDAR_EVIDENCE)) == policy.CALENDAR_EVIDENCE

    copied = policy.calendar_evidence()
    assert copied == policy.CALENDAR_EVIDENCE
    copied["years"].append(2028)
    copied["holiday_sources"]["2028"] = "https://example.invalid"
    assert policy.CALENDAR_EVIDENCE["years"] == [2026, 2027]
    assert "2028" not in policy.CALENDAR_EVIDENCE["holiday_sources"]

    legacy_2026 = {
        "year": 2026,
        "market_hours_source": policy.MARKET_HOURS_SOURCE,
        "holiday_source": policy.HOLIDAY_SOURCE_2026,
    }
    assert policy.is_valid_calendar_evidence(policy.CALENDAR_EVIDENCE) is True
    assert policy.is_valid_calendar_evidence(
        legacy_2026, quoted=_cn(2026, 9, 30, 14, 0), at=_cn(2026, 10, 7, 20, 0)
    ) is True
    # Legacy 2026-only calendar must be rejected for 2027, cross-year, missing, or naive inputs.
    assert policy.is_valid_calendar_evidence(
        legacy_2026, quoted=_cn(2026, 12, 31, 15, 0), at=_cn(2027, 1, 1, 10, 0)
    ) is False
    assert policy.is_valid_calendar_evidence(
        legacy_2026, quoted=_cn(2027, 1, 4, 9, 45), at=_cn(2027, 1, 4, 10, 0)
    ) is False
    assert policy.is_valid_calendar_evidence(legacy_2026) is False
    assert policy.is_valid_calendar_evidence(
        legacy_2026, quoted=datetime(2026, 9, 30, 14, 0), at=_cn(2026, 9, 30, 15, 0)
    ) is False
    assert policy.is_valid_calendar_evidence(
        legacy_2026, quoted=datetime(2026, 9, 30, 14, 0, tzinfo=_NullOffsetTZ()), at=_cn(2026, 9, 30, 15, 0)
    ) is False
    assert policy.is_valid_calendar_evidence(
        legacy_2026, quoted="2026-09-30T14:00:00+08:00", at=_cn(2026, 9, 30, 15, 0)  # type: ignore[arg-type]
    ) is False
    assert policy.is_valid_calendar_evidence({}) is False
    assert policy.is_valid_calendar_evidence(None) is False
