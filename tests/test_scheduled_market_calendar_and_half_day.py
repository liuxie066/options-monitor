"""Scheduled HK/US holiday & half-day trading calendar and scheduler regressions."""
from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path

import pytest

from src.application import scheduled_market_calendar as cal
from src.application.scan_scheduler import (
    daily_brief_recovery_cutoff,
    decide,
    next_daily_brief_fixed_report,
)


def _hk_schedule() -> dict:
    return {
        "enabled": True,
        "timezone": "Asia/Hong_Kong",
        "beijing_timezone": "Asia/Shanghai",
        "cron_interval_min": 10,
        "run_window": {
            "start": "09:30",
            "end": "16:00",
            "breaks": [{"start": "12:00", "end": "13:00"}],
        },
        "run_points": {
            "start_plus_min": 10,
            "hourly_minute": 0,
            "end_minus_min": 10,
        },
    }


def _us_schedule() -> dict:
    return {
        "enabled": True,
        "timezone": "America/New_York",
        "beijing_timezone": "Asia/Shanghai",
        "cron_interval_min": 10,
        "run_window": {"start": "09:30", "end": "16:00", "breaks": []},
        "run_points": {
            "start_plus_min": 10,
            "hourly_minute": 0,
            "end_minus_min": 10,
        },
        "gates": [
            {
                "type": "before",
                "timezone": "Asia/Shanghai",
                "time": "02:00",
                "day_offset_from_window_start": 1,
            }
        ],
    }


def test_2026_and_2027_bundled_calendars_load_and_keep_2027_hashes_intact() -> None:
    app_dir = Path("src/application")
    hk_2026 = cal.load_scheduled_market_calendar("HK", 2026)
    us_2026 = cal.load_scheduled_market_calendar("US", 2026)
    hk_2027 = cal.load_scheduled_market_calendar("HK", 2027)
    us_2027 = cal.load_scheduled_market_calendar("US", 2027)

    assert hk_2026 is not None and len(hk_2026.closed_dates) == 14
    assert hk_2026.half_days == frozenset({date(2026, 2, 16), date(2026, 12, 24), date(2026, 12, 31)})
    assert us_2026 is not None and len(us_2026.closed_dates) == 10
    assert date(2026, 7, 3) in us_2026.closed_dates
    assert us_2026.half_days == frozenset({date(2026, 11, 27), date(2026, 12, 24)})

    assert hk_2027 is not None
    assert hk_2027.half_days == frozenset({date(2027, 2, 5), date(2027, 12, 24), date(2027, 12, 31)})
    assert us_2027 is not None
    assert date(2027, 12, 24) in us_2027.closed_dates
    assert us_2027.half_days == frozenset({date(2027, 11, 26)})

    # Pinned 2027 calendar JSON payloads must remain byte-compatible with short_vol_metrics.
    def canonical_hash(path: Path) -> str:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    assert canonical_hash(app_dir / "hkex_hk_securities_2027.json") == (
        "e463ac66d3805e33180a0286dc392e2f3fa49c5c08b899106314828b39de20e2"
    )
    assert canonical_hash(app_dir / "us_equities_2027.json") == (
        "e9015474bb3d792ceaa982d6a3cb039e3d529200116f32a228ba50847a3e8d4c"
    )


def test_hk_christmas_eve_2026_half_day_narrows_window_and_skips_afternoon() -> None:
    cfg = _hk_schedule()
    state: dict = {}

    morning_allowed = [
        (datetime(2026, 12, 24, 1, 40, tzinfo=timezone.utc), True, "2026-12-24T09:40:00+08:00"),
        (datetime(2026, 12, 24, 2, 0, tzinfo=timezone.utc), True, "2026-12-24T10:00:00+08:00"),
        (datetime(2026, 12, 24, 2, 30, tzinfo=timezone.utc), False, None),
        (datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc), True, "2026-12-24T11:00:00+08:00"),
        (datetime(2026, 12, 24, 3, 30, tzinfo=timezone.utc), False, None),
        (datetime(2026, 12, 24, 3, 50, tzinfo=timezone.utc), True, "2026-12-24T11:50:00+08:00"),
    ]
    for now_utc, expect_notify, expect_report_target in morning_allowed:
        dec = decide(cfg, state, now_utc, account="lx", schedule_key="schedule")
        assert dec.in_run_window is True
        assert dec.should_run_scan is True
        assert dec.is_notify_window_open is expect_notify
        assert dec.run_window_start_beijing == "2026-12-24T09:30:00+08:00"
        assert dec.run_window_end_beijing == "2026-12-24T12:00:00+08:00"
        assert dec.scheduled_target_market == expect_report_target

    # Exact 12:00:00 close and all afternoon slots must be outside the run window.
    for now_utc in (
        datetime(2026, 12, 24, 4, 0, 0, tzinfo=timezone.utc),   # 12:00:00 HKT (exact close)
        datetime(2026, 12, 24, 4, 1, 0, tzinfo=timezone.utc),   # 12:01 HKT
        datetime(2026, 12, 24, 5, 0, 0, tzinfo=timezone.utc),   # 13:00 HKT (Issue #1571)
        datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc),   # 14:00 HKT
        datetime(2026, 12, 24, 7, 0, 0, tzinfo=timezone.utc),   # 15:00 HKT
        datetime(2026, 12, 24, 7, 50, 0, tzinfo=timezone.utc),  # 15:50 HKT
    ):
        dec = decide(cfg, state, now_utc, account="lx", schedule_key="schedule")
        assert dec.in_run_window is False
        assert dec.should_run_scan is False
        assert dec.is_notify_window_open is False
        assert dec.run_window_end_beijing == "2026-12-24T12:00:00+08:00"
        assert dec.next_run_market == "2026-12-28T09:40:00+08:00"


@pytest.mark.parametrize(
    ("now_utc", "expected_next_market"),
    [
        # 2026-02-16 LNY Eve afternoon -> skips Feb 17-19 LNY holidays to Feb 20 09:40
        (datetime(2026, 2, 16, 5, 0, tzinfo=timezone.utc), "2026-02-20T09:40:00+08:00"),
        # 2026-12-31 NYE afternoon -> skips 2027-01-01 + weekend to 2027-01-04 09:40
        (datetime(2026, 12, 31, 5, 0, tzinfo=timezone.utc), "2027-01-04T09:40:00+08:00"),
        # 2027-02-05 LNY Eve afternoon -> skips Feb 6-7 weekend + Feb 8-9 LNY to Feb 10 09:40
        (datetime(2027, 2, 5, 5, 0, tzinfo=timezone.utc), "2027-02-10T09:40:00+08:00"),
        # 2027-12-24 Christmas Eve afternoon -> skips Sat 25, Sun 26, Mon 27 to Tue 28 09:40
        (datetime(2027, 12, 24, 5, 0, tzinfo=timezone.utc), "2027-12-28T09:40:00+08:00"),
    ],
)
def test_hk_half_days_skip_following_multi_day_holidays(now_utc: datetime, expected_next_market: str) -> None:
    dec = decide(_hk_schedule(), {}, now_utc, account="lx", schedule_key="schedule")
    assert dec.in_run_window is False
    assert dec.should_run_scan is False
    assert dec.run_window_end_beijing.endswith("T12:00:00+08:00")
    assert dec.next_run_market == expected_next_market


def test_us_christmas_eve_2026_est_half_day_cross_midnight_beijing_window() -> None:
    cfg = _us_schedule()
    state: dict = {}

    # 12:50 EST == 2026-12-25 01:50+08:00 -> still inside narrowed 09:30-13:00 EST and before 02:00 CST gate
    pre_close = decide(
        cfg,
        state,
        datetime(2026, 12, 24, 17, 50, tzinfo=timezone.utc),
        account="lx",
        schedule_key="schedule",
    )
    assert pre_close.in_run_window is True
    assert pre_close.should_run_scan is True
    assert pre_close.is_notify_window_open is True
    assert pre_close.scheduled_target_market == "2026-12-24T12:50:00-05:00"
    assert pre_close.run_window_start_beijing == "2026-12-24T22:30:00+08:00"
    assert pre_close.run_window_end_beijing == "2026-12-25T02:00:00+08:00"

    # 13:00 EST (02:00+1 CST) and later must be outside run window and skip Dec 25 holiday + weekend.
    for now_utc in (
        datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc),   # 13:00 EST / 02:00+1 CST
        datetime(2026, 12, 24, 18, 10, tzinfo=timezone.utc),  # 13:10 EST / 02:10+1 CST
        datetime(2026, 12, 24, 19, 0, tzinfo=timezone.utc),   # 14:00 EST / 03:00+1 CST
        datetime(2026, 12, 24, 20, 50, tzinfo=timezone.utc),  # 15:50 EST / 04:50+1 CST
    ):
        dec = decide(cfg, state, now_utc, account="lx", schedule_key="schedule")
        assert dec.in_run_window is False
        assert dec.should_run_scan is False
        assert dec.is_notify_window_open is False
        assert dec.run_window_end_beijing == "2026-12-25T02:00:00+08:00"
        assert dec.next_run_market == "2026-12-28T09:40:00-05:00"


def test_us_edt_summer_half_day_narrows_to_0100_beijing_before_0200_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify EDT (UTC-4) 13:00 close converts to 01:00+1 CST and blocks 13:00/13:30 EDT."""
    cfg = _us_schedule()
    real_status = cal.scheduled_market_day_status

    def injected_status(market: str | None, market_date: date):
        if market == "US" and market_date == date(2026, 7, 2):
            return "half_day"
        return real_status(market, market_date)

    monkeypatch.setattr("src.application.scan_scheduler.scheduled_market_day_status", injected_status)

    # 12:50 EDT == 2026-07-02T16:50Z == 2026-07-03T00:50+08:00
    before_close = decide(cfg, {}, datetime(2026, 7, 2, 16, 50, tzinfo=timezone.utc), account="lx")
    assert before_close.in_run_window is True
    assert before_close.should_run_scan is True
    assert before_close.scheduled_target_market == "2026-07-02T12:50:00-04:00"
    assert before_close.run_window_start_beijing == "2026-07-02T21:30:00+08:00"
    assert before_close.run_window_end_beijing == "2026-07-03T01:00:00+08:00"

    # 13:00 EDT (01:00+1 CST) and 13:30 EDT (01:30+1 CST) are BEFORE the 02:00 CST gate,
    # so only half-day narrowing catches them.
    for now_utc in (
        datetime(2026, 7, 2, 17, 0, tzinfo=timezone.utc),   # 13:00 EDT
        datetime(2026, 7, 2, 17, 30, tzinfo=timezone.utc),  # 13:30 EDT
    ):
        dec = decide(cfg, {}, now_utc, account="lx")
        assert dec.in_run_window is False
        assert dec.should_run_scan is False
        assert dec.is_notify_window_open is False
        assert dec.run_window_end_beijing == "2026-07-03T01:00:00+08:00"
        # Next day 2026-07-03 is US Independence Day observed (full-day closed), plus weekend -> Jul 6!
        assert dec.next_run_market == "2026-07-06T09:40:00-04:00"


@pytest.mark.parametrize(
    ("cfg_fn", "now_utc", "expected_next"),
    [
        # US 2026-07-03 observed Independence Day -> full-day closed
        (_us_schedule, datetime(2026, 7, 3, 14, 0, tzinfo=timezone.utc), "2026-07-06T09:40:00-04:00"),
        # US 2027-12-24 observed Christmas -> full-day closed
        (_us_schedule, datetime(2027, 12, 24, 15, 0, tzinfo=timezone.utc), "2027-12-27T09:40:00-05:00"),
        # HK 2026-12-25 Christmas -> full-day closed
        (_hk_schedule, datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc), "2026-12-28T09:40:00+08:00"),
    ],
)
def test_full_day_holidays_are_outside_run_window(cfg_fn, now_utc: datetime, expected_next: str) -> None:
    dec = decide(cfg_fn(), {}, now_utc, account="lx", schedule_key="schedule")
    assert dec.in_run_window is False
    assert dec.should_run_scan is False
    assert dec.is_notify_window_open is False
    assert dec.next_run_market == expected_next


def test_recovery_cutoff_and_next_fixed_report_honor_half_days_and_holidays() -> None:
    hk = _hk_schedule()
    us = _us_schedule()

    # HK 2026-12-24 11:50 HKT recovery cutoff must end at 12:00 HKT (04:00Z), not 16:00 HKT (08:00Z).
    assert daily_brief_recovery_cutoff(
        schedule_cfg=hk,
        scheduled_target_market="2026-12-24T11:50:00+08:00",
    ) == "2026-12-24T04:00:00+00:00"

    # Next fixed report after HK 2026-12-24 11:50 HKT skips afternoon + Dec 25 + weekend -> Dec 28 09:40 HKT (01:40Z).
    assert next_daily_brief_fixed_report(
        schedule_cfg=hk,
        now_utc=datetime(2026, 12, 24, 3, 50, tzinfo=timezone.utc),
    ) == "2026-12-28T01:40:00+00:00"

    # Next fixed report after HK 2026-02-16 11:50 HKT skips Feb 17-19 LNY -> Feb 20 09:40 HKT (01:40Z).
    assert next_daily_brief_fixed_report(
        schedule_cfg=hk,
        now_utc=datetime(2026, 2, 16, 3, 50, tzinfo=timezone.utc),
    ) == "2026-02-20T01:40:00+00:00"

    # US 2026-11-27 12:50 EST recovery cutoff ends at 13:00 EST (18:00Z).
    assert daily_brief_recovery_cutoff(
        schedule_cfg=us,
        scheduled_target_market="2026-11-27T12:50:00-05:00",
    ) == "2026-11-27T18:00:00+00:00"


def test_uncovered_future_year_falls_back_to_regular_weekday() -> None:
    assert cal.scheduled_market_day_status("HK", date(2028, 12, 25)) == "regular"
    assert cal.scheduled_market_day_status("US", date(2028, 12, 25)) == "regular"
    assert cal.scheduled_market_day_status("HK", date(2028, 12, 23)) == "closed"  # Saturday
