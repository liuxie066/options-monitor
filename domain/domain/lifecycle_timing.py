"""Pure lifecycle receipt timing and its stable JSON identity."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

TIMING_POLICY_SCHEMA = "lifecycle_timing_policy.v1"
EFFECTIVE_TIMING_SCHEMA = "effective_lifecycle_timing.v3"
PAIRING_WINDOW_MS = 15 * 60 * 1000
EARLY_LIFECYCLE_STOCK_OPTION_WINDOW_MS = 5 * 60 * 1000
SETTLEMENT_DEADLINE_OPEN_OFFSET_MINUTES = 120


def stock_trade_near_option_event(option_trade_time_ms: int, stock_trade_time_ms: int) -> bool:
    return (
        option_trade_time_ms > 0 and stock_trade_time_ms > 0
        and abs(stock_trade_time_ms - option_trade_time_ms) <= EARLY_LIFECYCLE_STOCK_OPTION_WINDOW_MS
    )

INSTRUMENT_POLICY_SCHEMA = "lifecycle_instrument_policy.v1"
INSTRUMENT_POLICY_REGISTRY: dict[str, dict[str, Any]] = {
    "US:standard_equity_option": {
        "schema_version": INSTRUMENT_POLICY_SCHEMA,
        "policy_id": "us_standard_equity_option.v1",
        "market": "US",
        "contract_class": "standard_equity_option",
        "underlying_security_type": "equity",
        "exercise_style": "american",
        "settlement_style": "physical",
        "timezone": "America/New_York",
        "last_trade_session_close": "16:00:00",
        "half_trade_session_close": "13:00:00",
        "settlement_deadline_open_offset_minutes": SETTLEMENT_DEADLINE_OPEN_OFFSET_MINUTES,
    },
    "HK:standard_equity_option": {
        "schema_version": INSTRUMENT_POLICY_SCHEMA,
        "policy_id": "hk_standard_equity_option.v1",
        "market": "HK",
        "contract_class": "standard_equity_option",
        "underlying_security_type": "equity",
        "exercise_style": "american",
        "settlement_style": "physical",
        "timezone": "Asia/Hong_Kong",
        "last_trade_session_close": "16:00:00",
        "half_trade_session_close": "12:00:00",
        "settlement_deadline_open_offset_minutes": SETTLEMENT_DEADLINE_OPEN_OFFSET_MINUTES,
    },
}


def instrument_policy_matches(
    stored_policy: Any,
    authoritative_policy: Mapping[str, Any],
) -> bool:
    """Match an instrument policy dict against the authoritative registry entry.

    Accepts either:
    1. Exact full dictionary equality (current policies carrying ``exercise_style``), or
    2. Legacy v1 sealed policies that omit only ``exercise_style`` while matching every
       other key and value strictly. Any explicit wrong ``exercise_style``, missing other
       key, extra key, or value drift is rejected.
    """
    if not isinstance(stored_policy, Mapping) or not isinstance(authoritative_policy, Mapping):
        return False
    stored = dict(stored_policy)
    authoritative = dict(authoritative_policy)
    if stored == authoritative:
        return True
    if "exercise_style" in stored or "exercise_style" not in authoritative:
        return False
    legacy_authoritative = {k: v for k, v in authoritative.items() if k != "exercise_style"}
    return stored == legacy_authoritative


def settlement_deadline_for_trading_day(
    *,
    market: str,
    trading_day_ymd: str,
    session_type: str,
) -> datetime:
    """Return T+1 settlement gate at session open + 2h, capped at session close."""
    market_value = str(market or "").strip().upper()
    registry = INSTRUMENT_POLICY_REGISTRY.get(f"{market_value}:standard_equity_option")
    if registry is None:
        raise ValueError(f"unsupported lifecycle settlement market: {market_value}")
    zone = ZoneInfo(str(registry["timezone"]))
    trading_day = _session_calendar_date(trading_day_ymd)
    session = str(session_type or "").strip().upper()
    if session == "TRADING":
        session = "WHOLE"
    hours_by_session = _REGULAR_SESSION_HOURS.get(market_value, {})
    intervals = hours_by_session.get(session)
    if not intervals:
        raise ValueError(f"unsupported settlement session type: {market_value}:{session}")
    open_time = intervals[0][0]
    close_time = intervals[-1][1]
    offset_minutes = int(
        registry.get("settlement_deadline_open_offset_minutes")
        or SETTLEMENT_DEADLINE_OPEN_OFFSET_MINUTES
    )
    open_dt = datetime.combine(trading_day, open_time, tzinfo=zone)
    close_dt = datetime.combine(trading_day, close_time, tzinfo=zone)
    return min(open_dt + timedelta(minutes=offset_minutes), close_dt)


def settlement_session_close_for_trading_day(
    *,
    market: str,
    trading_day_ymd: str,
    session_type: str,
) -> datetime:
    """Return T+1 market session close used as passive late-assignment guard upper bound."""
    market_value = str(market or "").strip().upper()
    registry = INSTRUMENT_POLICY_REGISTRY.get(f"{market_value}:standard_equity_option")
    if registry is None:
        raise ValueError(f"unsupported lifecycle settlement market: {market_value}")
    zone = ZoneInfo(str(registry["timezone"]))
    trading_day = _session_calendar_date(trading_day_ymd)
    session = str(session_type or "").strip().upper()
    if session == "TRADING":
        session = "WHOLE"
    hours_by_session = _REGULAR_SESSION_HOURS.get(market_value, {})
    intervals = hours_by_session.get(session)
    if not intervals:
        raise ValueError(f"unsupported settlement session type: {market_value}:{session}")
    return datetime.combine(trading_day, intervals[-1][1], tzinfo=zone)


def late_assignment_guard_end_ms(
    policy: Mapping[str, Any] | None,
    *,
    expiration_ymd: str | None = None,
) -> int | None:
    """Return T+1 market session close for passive late-assignment conflict detection."""
    timing = dict(policy or {})
    try:
        deadline_ms = int(timing.get("settlement_deadline_ms") or 0)
    except (TypeError, ValueError, OverflowError):
        deadline_ms = 0
    market = str(timing.get("market") or "").strip().upper()
    exp_text = str(expiration_ymd or "").strip()
    if market and exp_text and isinstance(timing.get("trading_days"), list):
        try:
            exp_date = date.fromisoformat(exp_text)
            following = [
                row
                for row in timing.get("trading_days") or []
                if isinstance(row, Mapping)
                and str(row.get("date") or "").strip()
                and date.fromisoformat(str(row.get("date")).strip()) > exp_date
                and str(row.get("type") or "").strip().upper()
                in {"WHOLE", "MORNING", "AFTERNOON", "TRADING"}
            ]
            if following:
                first_day = min(following, key=lambda item: str(item["date"]))
                close_dt = settlement_session_close_for_trading_day(
                    market=market,
                    trading_day_ymd=str(first_day["date"]).strip(),
                    session_type=str(first_day["type"]).strip(),
                )
                return max(deadline_ms, int(close_dt.timestamp() * 1000))
        except (TypeError, ValueError):
            pass
    if deadline_ms > 0:
        return deadline_ms + 6 * 3_600_000
    return None


_REGULAR_SESSION_HOURS = {
    "US": {"WHOLE": ((time(9, 30), time(16)),), "MORNING": ((time(9, 30), time(13)),)},
    "HK": {
        "WHOLE": ((time(9, 30), time(12)), (time(13), time(16))),
        "MORNING": ((time(9, 30), time(12)),), "AFTERNOON": ((time(13), time(16)),),
    },
}


def _session_calendar_date(value: Any) -> date:
    if not isinstance(value, str):
        raise ValueError("calendar_invalid")
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise ValueError("calendar_invalid") from None
    if day.isoformat() != value:
        raise ValueError("calendar_invalid")
    return day


def regular_trading_intervals(
    calendar: Mapping[str, Any], *, market: str, source_date: date, current_date: date,
) -> list[tuple[date, datetime, datetime]]:
    """Native complete-calendar sessions shared by references and valuations."""
    if not isinstance(calendar, Mapping) or market not in _REGULAR_SESSION_HOURS:
        raise ValueError("calendar_invalid")
    if calendar.get("coverage_complete") is not True or calendar.get("pagination_complete") is not True:
        raise ValueError("calendar_incomplete")
    start = _session_calendar_date(calendar.get("request_start"))
    end = _session_calendar_date(calendar.get("request_end"))
    if start > end:
        raise ValueError("calendar_invalid")
    if start >= source_date or end < current_date:
        raise ValueError("calendar_coverage_insufficient")
    sessions = calendar.get("sessions")
    if not isinstance(sessions, Mapping):
        raise ValueError("calendar_invalid")
    zone = ZoneInfo(INSTRUMENT_POLICY_REGISTRY[f"{market}:standard_equity_option"]["timezone"])
    intervals = []
    for raw_day, kind in sessions.items():
        day = _session_calendar_date(raw_day)
        if not start <= day <= end or not isinstance(kind, str) or kind not in {"WHOLE", "MORNING", "AFTERNOON"}:
            raise ValueError("calendar_invalid")
        if kind not in _REGULAR_SESSION_HOURS[market]:
            raise ValueError("calendar_day_type_unsupported")
        for opening, closing in _REGULAR_SESSION_HOURS[market][kind]:
            intervals.append((day, datetime.combine(day, opening, zone).astimezone(timezone.utc),
                              datetime.combine(day, closing, zone).astimezone(timezone.utc)))
    return sorted(intervals)


def effective_intraday_trading_age_seconds(
    *,
    market: str,
    observed_at_utc: datetime,
    now_utc: datetime,
    calendar: Mapping[str, Any],
) -> float:
    """Return elapsed regular-session trading seconds within the same trading day.

    Only scheduled intraday breaks (such as HK lunch 12:00-13:00 on WHOLE days)
    are excluded. Cross-day spans, non-trading days, half-day post-close times,
    pre-open observations, and future timestamps are rejected.
    """
    market_code = str(market or "").strip().upper()
    if market_code not in _REGULAR_SESSION_HOURS:
        raise ValueError("session_age_market_invalid")
    if (
        not isinstance(observed_at_utc, datetime)
        or not isinstance(now_utc, datetime)
        or observed_at_utc.tzinfo is None
        or observed_at_utc.utcoffset() is None
        or now_utc.tzinfo is None
        or now_utc.utcoffset() is None
    ):
        raise ValueError("session_age_timestamp_invalid")
    observed = observed_at_utc.astimezone(timezone.utc)
    now = now_utc.astimezone(timezone.utc)
    if observed > now:
        raise ValueError("underlier_update_time_in_future")
    zone = ZoneInfo(INSTRUMENT_POLICY_REGISTRY[f"{market_code}:standard_equity_option"]["timezone"])
    observed_local = observed.astimezone(zone)
    now_local = now.astimezone(zone)
    if observed_local.date() != now_local.date():
        raise ValueError("session_age_cross_day")
    today = now_local.date()
    intervals = regular_trading_intervals(
        calendar, market=market_code, source_date=today, current_date=today,
    )
    day_intervals = [(start, end) for day, start, end in intervals if day == today]
    if not day_intervals:
        raise ValueError("session_age_non_trading_day")
    if not any(start <= now <= end for start, end in day_intervals):
        raise ValueError("session_age_outside_regular_session")
    if observed < day_intervals[0][0]:
        raise ValueError("session_age_before_open")
    elapsed = 0.0
    for seg_start, seg_end in day_intervals:
        overlap_start = max(observed, seg_start)
        overlap_end = min(now, seg_end)
        if overlap_end > overlap_start:
            elapsed += (overlap_end - overlap_start).total_seconds()
    return round(elapsed, 3)


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def effective_last_trade_cutoff_ms(
    policy: dict[str, Any], *, expiration_ymd: str | None = None,
) -> int:
    """Apply the expiration session to registry cutoffs, including stored v1 rows."""
    cutoff = int(policy.get("last_trade_cutoff_ms") or 0)
    if policy.get("last_trade_cutoff_source") != "instrument_policy_registry" or cutoff <= 0:
        return cutoff
    registry = INSTRUMENT_POLICY_REGISTRY.get(
        f"{str(policy.get('market') or '').upper()}:standard_equity_option"
    )
    if registry is None:
        return cutoff
    zone = ZoneInfo(str(registry["timezone"]))
    expiration = (
        date.fromisoformat(expiration_ymd)
        if expiration_ymd
        else datetime.fromtimestamp(cutoff / 1000, zone).date()
    )
    session = next((
        str(row.get("type") or "").upper()
        for row in policy.get("trading_days") or []
        if isinstance(row, dict) and row.get("date") == expiration.isoformat()
    ), None)
    # Some older policies only froze following days. Retain their authoritative
    # cutoff when the expiration session is absent; never roll the contract date.
    if session is None:
        return cutoff
    if session not in {"WHOLE", "MORNING", "AFTERNOON", "TRADING"}:
        raise ValueError("contract expiration is not a calendar trading day")
    close_key = "half_trade_session_close" if session == "MORNING" else "last_trade_session_close"
    return int(datetime.combine(
        expiration, time.fromisoformat(str(registry[close_key])), tzinfo=zone,
    ).timestamp() * 1000)


def derive_effective_lifecycle_timing(
    *,
    policy: dict[str, Any],
    option_close_evidence: Iterable[dict[str, Any]],
    expiration_ymd: str | None = None,
) -> dict[str, Any]:
    timing = dict(policy or {})
    if str(timing.get("policy_schema") or "") != TIMING_POLICY_SCHEMA:
        raise ValueError("lifecycle timing policy is unavailable")
    accepted: list[int] = []
    for item in option_close_evidence:
        if (
            not isinstance(item, dict)
            or str(item.get("evidence_type") or "").strip().lower()
            != "option_zero_price_close"
        ):
            continue
        try:
            received_at_ms = int(item.get("received_at_ms") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if received_at_ms > 0:
            accepted.append(received_at_ms)
    if not accepted:
        raise ValueError("first accepted option close receipt is unavailable")
    received_at_ms = min(accepted)
    cutoff = effective_last_trade_cutoff_ms(timing, expiration_ymd=expiration_ymd)
    pairing_until = received_at_ms + PAIRING_WINDOW_MS
    return {
        "schema_version": EFFECTIVE_TIMING_SCHEMA,
        "case_id": str(timing.get("case_id") or "").strip(),
        "last_trade_cutoff_ms": cutoff,
        "pairing_until_ms": pairing_until,
        # Early assignment can precede expiration; querying is not a negative-evidence decision.
        "review_after_ms": pairing_until,
        # This persisted boundary remains the final negative-evidence gate and
        # stock-leg matching upper bound, not the first time we may query evidence.
        "settlement_deadline_ms": int(timing.get("settlement_deadline_ms") or 0),
        "settlement_style": str(timing.get("settlement_style") or "").strip().lower(),
        # Preserve the immutable policy's audit identity. Scheduling separately
        # includes EFFECTIVE_TIMING_SCHEMA so old cached attempts are replanned.
        "timing_policy_hash": canonical_hash(timing),
        "first_option_close_received_at_ms": received_at_ms,
        "last_option_close_received_at_ms": max(accepted),
    }
