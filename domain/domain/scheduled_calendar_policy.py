"""Pure domain verification for cross-year native and reviewed next-year calendars."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from typing import Any
from zoneinfo import ZoneInfo

from domain.domain.lifecycle_timing import (
    INSTRUMENT_POLICY_REGISTRY,
    _REGULAR_SESSION_HOURS,
    _session_calendar_date,
)


def _canonical_json_sha256(value: Any) -> str:
    encoded = json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()

SCHEDULED_NEXT_YEAR_CALENDAR_SCHEMA = "om.scheduled-next-year-calendar.v1"

# Pinned cryptographic trust anchors only (no duplicated holiday tables or src imports).
# Domain independently derives the full expected trading-day set and session types for
# any requested range after verifying the official dataset payload against dataset_hash.
REVIEWED_SCHEDULED_YEAR_ANCHORS: dict[tuple[str, int], dict[str, str]] = {
    ("HK", 2027): {
        "source": "hkex_scheduled_securities",
        "dataset_version": "HKEX_CT07726_2027_v1",
        "dataset_hash": "e463ac66d3805e33180a0286dc392e2f3fa49c5c08b899106314828b39de20e2",
    },
    ("US", 2027): {
        "source": "nyse_scheduled_equities_broker_nasdaq_applicability",
        "dataset_version": "NYSE_2027_TRADESTATION_20261109_v1",
        "dataset_hash": "e9015474bb3d792ceaa982d6a3cb039e3d529200116f32a228ba50847a3e8d4c",
    },
}

_SCHEDULED_NEXT_YEAR_FIELDS = frozenset(
    {
        "schema_version",
        "market",
        "year",
        "source",
        "dataset_version",
        "dataset_hash",
        "dataset_payload",
        "coverage_start",
        "coverage_end",
        "request_start",
        "request_end",
        "first_open_date",
        "first_open_utc",
        "sessions",
        "sessions_sha256",
        "future_opend_status",
    }
)


def _derive_reviewed_year_from_payload(
    *,
    payload: Any,
    market: str,
    expected_year: int,
    request_start: date,
    request_end: date,
) -> tuple[dict[str, str], date, str, str, str, str]:
    """Verify official reviewed payload against pinned SHA-256 and derive full range."""
    anchor = REVIEWED_SCHEDULED_YEAR_ANCHORS.get((market, expected_year))
    if anchor is None:
        raise ValueError("scheduled_next_year_unreviewed")
    if not isinstance(payload, Mapping):
        raise ValueError("scheduled_next_year_dataset_payload_invalid")
    if _canonical_json_sha256(payload) != anchor["dataset_hash"]:
        raise ValueError("scheduled_next_year_dataset_hash_mismatch")

    payload_market = str(payload.get("market") or "").strip().upper()
    dataset_version = payload.get("dataset_version")
    tz_name = INSTRUMENT_POLICY_REGISTRY[f"{market}:standard_equity_option"]["timezone"]
    if (
        payload_market != market
        or dataset_version != anchor["dataset_version"]
        or str(payload.get("timezone") or "").strip() != tz_name
    ):
        raise ValueError("scheduled_next_year_dataset_payload_invalid")

    cov_start = _session_calendar_date(payload.get("coverage_start"))
    cov_end = _session_calendar_date(payload.get("coverage_end"))
    if cov_start != date(expected_year, 1, 1) or cov_end != date(expected_year, 12, 31):
        raise ValueError("scheduled_next_year_coverage_mismatch")
    if not cov_start <= request_start <= request_end <= cov_end:
        raise ValueError("scheduled_next_year_range_mismatch")

    raw_weekend = payload.get("weekend_closed")
    raw_closed = payload.get("closed_dates")
    raw_half = payload.get("half_days")
    if (
        not isinstance(raw_weekend, list)
        or not isinstance(raw_closed, list)
        or not isinstance(raw_half, list)
    ):
        raise ValueError("scheduled_next_year_dataset_payload_invalid")
    if any(type(day) is not int or not 0 <= day <= 6 for day in raw_weekend):
        raise ValueError("scheduled_next_year_dataset_payload_invalid")
    weekend_closed = frozenset(raw_weekend)
    closed_dates = frozenset(_session_calendar_date(item) for item in raw_closed)
    half_days = frozenset(_session_calendar_date(item) for item in raw_half)
    if closed_dates & half_days or any(not cov_start <= d <= cov_end for d in closed_dates | half_days):
        raise ValueError("scheduled_next_year_dataset_payload_invalid")

    full_year: dict[date, str] = {}
    cursor = cov_start
    while cursor <= cov_end:
        if cursor.weekday() not in weekend_closed and cursor not in closed_dates:
            full_year[cursor] = "MORNING" if cursor in half_days else "WHOLE"
        cursor += timedelta(days=1)
    if not full_year:
        raise ValueError("scheduled_next_year_dataset_payload_invalid")

    first_open_date = min(full_year)
    first_open_kind = full_year[first_open_date]
    first_open_time = _REGULAR_SESSION_HOURS[market][first_open_kind][0][0]
    first_open_utc = (
        datetime.combine(first_open_date, first_open_time, ZoneInfo(tz_name))
        .astimezone(timezone.utc)
        .isoformat()
    )
    expected_sessions = {
        day.isoformat(): kind
        for day, kind in full_year.items()
        if request_start <= day <= request_end
    }
    return (
        expected_sessions,
        first_open_date,
        first_open_utc,
        cov_start.isoformat(),
        cov_end.isoformat(),
        str(dataset_version),
    )


def validate_native_future_receipt(
    *,
    future_receipt: Any,
    market: str,
    current_end: date,
    reviewed_dataset: Any = None,
) -> tuple[str, date, date, dict[str, str]]:
    """Validate an unmodified native next-year OpenD trading-days receipt.

    For reviewed years with non-empty native rows, independently verifies the
    official dataset payload against its pinned SHA-256 and requires the native
    trading-day set and session types to match the entire requested range.
    """
    if market not in _REGULAR_SESSION_HOURS:
        raise ValueError("calendar_invalid")
    if current_end != date(current_end.year, 12, 31):
        raise ValueError("future_calendar_requires_year_end_split")
    if not isinstance(future_receipt, Mapping) or set(future_receipt) != {"start", "end", "receipt"}:
        raise ValueError("future_calendar_receipt_schema_invalid")
    future_start = _session_calendar_date(future_receipt.get("start"))
    future_end = _session_calendar_date(future_receipt.get("end"))
    expected_year = current_end.year + 1
    if (
        future_start != date(expected_year, 1, 1)
        or future_end.year != expected_year
        or future_start > future_end
    ):
        raise ValueError("future_calendar_range_invalid")
    receipt = future_receipt.get("receipt")
    if (
        not isinstance(receipt, Mapping)
        or type(receipt.get("retcode")) is not int
        or receipt.get("retcode") != 0
        or receipt.get("coverage_complete") is not True
        or receipt.get("pagination_complete") is not True
        or type(receipt.get("page_count")) is not int
        or receipt.get("page_count") != 1
    ):
        raise ValueError("future_calendar_receipt_incomplete")
    rows = receipt.get("rows")
    if type(rows) is not list or any(not isinstance(row, Mapping) for row in rows):
        raise ValueError("future_calendar_rows_invalid")
    if not rows:
        if reviewed_dataset is not None:
            raise ValueError("future_calendar_unexpected_reviewed_dataset")
        return "empty", future_start, future_end, {}

    sessions: dict[str, str] = {}
    for row in rows:
        raw_day = row.get("time") or row.get("date") or row.get("trade_date")
        day = _session_calendar_date(raw_day)
        if not future_start <= day <= future_end:
            raise ValueError("future_calendar_date_outside_request")
        raw_kind = row.get("trade_date_type")
        if not isinstance(raw_kind, str):
            raise ValueError("future_calendar_row_invalid")
        kind = raw_kind.strip().upper()
        if kind not in {"WHOLE", "MORNING", "AFTERNOON"}:
            raise ValueError("future_calendar_row_invalid")
        if kind not in _REGULAR_SESSION_HOURS[market]:
            raise ValueError("calendar_day_type_unsupported")
        if raw_day in sessions:
            raise ValueError("future_calendar_duplicate_date")
        sessions[raw_day] = kind

    if (market, expected_year) in REVIEWED_SCHEDULED_YEAR_ANCHORS:
        if reviewed_dataset is None:
            raise ValueError("future_calendar_reviewed_dataset_required")
        expected_sessions, *_ = _derive_reviewed_year_from_payload(
            payload=reviewed_dataset,
            market=market,
            expected_year=expected_year,
            request_start=future_start,
            request_end=future_end,
        )
        if sessions != expected_sessions:
            raise ValueError("future_calendar_source_conflict")
    elif reviewed_dataset is not None:
        raise ValueError("future_calendar_unexpected_reviewed_dataset")

    return "rows", future_start, future_end, sessions


def validate_scheduled_next_year_calendar(
    *,
    scheduled: Any,
    market: str,
    expected_year: int,
    expected_request_start: date,
    expected_request_end: date,
) -> list[tuple[date, datetime, datetime]]:
    """Verify a reviewed next-year scheduled calendar payload and return UTC intervals."""
    if market not in _REGULAR_SESSION_HOURS:
        raise ValueError("scheduled_next_year_market_invalid")
    if not isinstance(scheduled, Mapping) or set(scheduled) != _SCHEDULED_NEXT_YEAR_FIELDS:
        raise ValueError("scheduled_next_year_schema_invalid")
    if scheduled.get("schema_version") != SCHEDULED_NEXT_YEAR_CALENDAR_SCHEMA:
        raise ValueError("scheduled_next_year_schema_invalid")
    if scheduled.get("future_opend_status") != "empty":
        raise ValueError("scheduled_next_year_future_status_invalid")
    if scheduled.get("market") != market:
        raise ValueError("scheduled_next_year_market_mismatch")
    year = scheduled.get("year")
    if type(year) is not int or year != expected_year:
        raise ValueError("scheduled_next_year_year_mismatch")

    anchor = REVIEWED_SCHEDULED_YEAR_ANCHORS.get((market, expected_year))
    if anchor is None:
        raise ValueError("scheduled_next_year_unreviewed")
    if scheduled.get("source") != anchor["source"]:
        raise ValueError("scheduled_next_year_source_mismatch")
    if scheduled.get("dataset_version") != anchor["dataset_version"]:
        raise ValueError("scheduled_next_year_dataset_version_mismatch")
    if scheduled.get("dataset_hash") != anchor["dataset_hash"]:
        raise ValueError("scheduled_next_year_dataset_hash_mismatch")

    req_start = _session_calendar_date(scheduled.get("request_start"))
    req_end = _session_calendar_date(scheduled.get("request_end"))
    if req_start != expected_request_start or req_end != expected_request_end:
        raise ValueError("scheduled_next_year_range_mismatch")

    (
        expected_sessions,
        derived_first_open_date,
        derived_first_open_utc,
        derived_cov_start,
        derived_cov_end,
        derived_version,
    ) = _derive_reviewed_year_from_payload(
        payload=scheduled.get("dataset_payload"),
        market=market,
        expected_year=expected_year,
        request_start=req_start,
        request_end=req_end,
    )
    if req_start.isoformat() != derived_cov_start:
        raise ValueError("scheduled_next_year_range_mismatch")
    if scheduled.get("dataset_version") != derived_version:
        raise ValueError("scheduled_next_year_dataset_version_mismatch")
    if scheduled.get("coverage_start") != derived_cov_start or scheduled.get("coverage_end") != derived_cov_end:
        raise ValueError("scheduled_next_year_coverage_mismatch")
    if (
        scheduled.get("first_open_date") != derived_first_open_date.isoformat()
        or scheduled.get("first_open_utc") != derived_first_open_utc
    ):
        raise ValueError("scheduled_next_year_first_open_mismatch")

    sessions = scheduled.get("sessions")
    sessions_sha256 = scheduled.get("sessions_sha256")
    if not isinstance(sessions, Mapping) or not isinstance(sessions_sha256, str):
        raise ValueError("scheduled_next_year_sessions_invalid")
    if dict(sessions) != expected_sessions:
        raise ValueError("scheduled_next_year_sessions_mismatch")
    if _canonical_json_sha256(expected_sessions) != sessions_sha256:
        raise ValueError("scheduled_next_year_sessions_hash_mismatch")

    zone = ZoneInfo(INSTRUMENT_POLICY_REGISTRY[f"{market}:standard_equity_option"]["timezone"])
    intervals: list[tuple[date, datetime, datetime]] = []
    for raw_day, kind in expected_sessions.items():
        day = date.fromisoformat(raw_day)
        for opening, closing in _REGULAR_SESSION_HOURS[market][kind]:
            intervals.append(
                (
                    day,
                    datetime.combine(day, opening, zone).astimezone(timezone.utc),
                    datetime.combine(day, closing, zone).astimezone(timezone.utc),
                )
            )
    intervals.sort()
    return intervals


__all__ = [
    "REVIEWED_SCHEDULED_YEAR_ANCHORS",
    "SCHEDULED_NEXT_YEAR_CALENDAR_SCHEMA",
    "validate_native_future_receipt",
    "validate_scheduled_next_year_calendar",
]
