"""Pure closed-market reference eligibility for option_candidates only.

The caller supplies a just-fetched underlier observation and an authoritative,
complete provider calendar. This policy neither fetches quotes nor grants live
scan eligibility. Returned timestamps are ISO 8601 UTC strings; failures expose
stable ValueError reason codes without replacing provider source times.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone
import math
from numbers import Real
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from domain.domain.lifecycle_timing import (
    _session_calendar_date,
    regular_trading_intervals as _calendar_intervals,
)
from domain.domain.scheduled_calendar_policy import (
    validate_native_future_receipt,
    validate_scheduled_next_year_calendar,
)

OPTION_QUOTE_INTEGRITY_VERSION = "quote_integrity.v2"
OPTION_SPOT_MAX_SYNC_DRIFT_SECONDS = 120.0
OPTION_IV_MIN_CONSERVATIVE = 0.03
OPTION_IV_MAX_CONSERVATIVE = 3.00
AMERICAN_INTRINSIC_LOWER_BOUND_TOLERANCE = 0.01
_FIRST_30M_OPEN_START = time(9, 30)
_FIRST_30M_OPEN_END = time(10, 0)

_MARKET_TIMEZONES = {
    "US": ZoneInfo("America/New_York"),
    "HK": ZoneInfo("Asia/Hong_Kong"),
}
_INACTIVE_MARKET_STATES = frozenset(
    {
        "CLOSED",
        "REST",
        "WAITING_OPEN",
        "PRE_MARKET_BEGIN",
        "PRE_MARKET_END",
        "AFTER_HOURS_BEGIN",
        "AFTER_HOURS_END",
        "AFTERNOON_END",
        "NIGHT_OPEN",
        "NIGHT_END",
        "NIGHT",
        "OVERNIGHT_BEGIN",
        "OVERNIGHT_END",
        "OVERNIGHT",
    }
)
def resolve_closed_market_reference(
    *,
    observation: Mapping[str, Any],
    calendar: Mapping[str, Any],
    now_utc: datetime,
) -> dict[str, Any]:
    """Resolve the latest reference day and its exclusive next-opening cutoff.

    Eligibility requires an explicitly zoned source timestamp on the latest
    provider trading day whose first interval has opened, at or after that
    opening and no later than now. A scheduled regular interval always blocks
    reference use, even if the provider state still says CLOSED. During HK lunch
    the morning's reference expires at 13:00; close-auction source updates after
    the regular close remain eligible once the provider state is inactive.

    Calendar bounds must begin before the source's market-local date and cover
    now through a known future interval opening. Missing session dates inside
    those complete bounds are provider-declared non-trading days.
    """
    if not isinstance(now_utc, datetime):
        raise ValueError("now_utc_invalid")
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("now_utc_timezone_required")
    now = now_utc.astimezone(timezone.utc)
    if not isinstance(observation, Mapping):
        raise ValueError("observation_invalid")
    market = observation.get("market")
    if not isinstance(market, str) or market not in _MARKET_TIMEZONES:
        raise ValueError("market_invalid")
    code = observation.get("code")
    if not isinstance(code, str) or not code.startswith(f"{market}.") or not code[len(market) + 1:].strip():
        raise ValueError("underlier_code_invalid")
    if observation.get("sec_status") != "NORMAL" or observation.get("suspension") is not False:
        raise ValueError("security_not_normal")
    price = observation.get("last_price")
    if isinstance(price, bool) or not isinstance(price, Real):
        raise ValueError("underlier_price_invalid")
    try:
        price = float(price)
    except (ValueError, OverflowError):
        raise ValueError("underlier_price_invalid") from None
    if not math.isfinite(price) or price <= 0:
        raise ValueError("underlier_price_invalid")
    market_state = observation.get("market_state")
    if not isinstance(market_state, str) or market_state not in _INACTIVE_MARKET_STATES:
        raise ValueError("market_state_not_inactive")
    raw_observed_at = observation.get("observed_at_utc")
    if not isinstance(raw_observed_at, str):
        raise ValueError("observed_at_utc_invalid")
    try:
        observed_at = datetime.fromisoformat(raw_observed_at)
    except ValueError:
        raise ValueError("observed_at_utc_invalid") from None
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("observed_at_utc_timezone_required")
    observed_at = observed_at.astimezone(timezone.utc)
    if observed_at > now:
        raise ValueError("observation_in_future")
    source_date = observed_at.astimezone(_MARKET_TIMEZONES[market]).date()
    current_date = now.astimezone(_MARKET_TIMEZONES[market]).date()
    if not isinstance(calendar, Mapping):
        raise ValueError("calendar_invalid")
    has_future_receipt = "future_receipt" in calendar
    has_scheduled = "scheduled_next_year" in calendar
    has_reviewed_dataset = "reviewed_next_year_dataset" in calendar
    if has_scheduled and not has_future_receipt:
        raise ValueError("scheduled_next_year_requires_future_receipt")
    if has_reviewed_dataset and (not has_future_receipt or has_scheduled):
        raise ValueError("calendar_invalid")
    scheduled_intervals = None
    if has_future_receipt:
        base_keys = {"request_start", "request_end", "sessions", "coverage_complete", "pagination_complete"}
        allowed_keys = (
            base_keys
            | {"future_receipt"}
            | ({"scheduled_next_year"} if has_scheduled else set())
            | ({"reviewed_next_year_dataset"} if has_reviewed_dataset else set())
        )
        if set(calendar) != allowed_keys:
            raise ValueError("calendar_invalid")
        if calendar.get("coverage_complete") is not True or calendar.get("pagination_complete") is not True:
            raise ValueError("calendar_incomplete")
        req_start = _session_calendar_date(calendar.get("request_start"))
        current_end = _session_calendar_date(calendar.get("request_end"))
        if req_start.year != current_end.year:
            raise ValueError("cross_year_calendar_first_segment_must_stay_within_single_year")
        base_sessions = calendar.get("sessions")
        if not isinstance(base_sessions, Mapping):
            raise ValueError("calendar_invalid")
        for raw_day in base_sessions:
            day = _session_calendar_date(raw_day)
            if not req_start <= day <= current_end:
                raise ValueError("calendar_invalid")
        future_status, future_start, future_end, future_sessions = validate_native_future_receipt(
            future_receipt=calendar["future_receipt"],
            market=market,
            current_end=current_end,
            reviewed_dataset=calendar.get("reviewed_next_year_dataset"),
        )
        if has_scheduled:
            if future_status != "empty":
                raise ValueError("scheduled_next_year_requires_empty_future_receipt")
            scheduled_intervals = validate_scheduled_next_year_calendar(
                scheduled=calendar["scheduled_next_year"],
                market=market,
                expected_year=future_start.year,
                expected_request_start=future_start,
                expected_request_end=future_end,
            )
            native_sessions = dict(base_sessions)
        elif future_status == "rows":
            native_sessions = {**dict(base_sessions), **future_sessions}
        else:
            native_sessions = dict(base_sessions)
        intervals = _calendar_intervals(
            {
                "request_start": req_start.isoformat(),
                "request_end": future_end.isoformat(),
                "coverage_complete": True,
                "pagination_complete": True,
                "sessions": native_sessions,
            },
            market=market,
            source_date=source_date,
            current_date=current_date,
        )
    else:
        intervals = _calendar_intervals(
            calendar,
            market=market,
            source_date=source_date,
            current_date=current_date,
        )
        req_start = _session_calendar_date(calendar.get("request_start"))
        req_end = _session_calendar_date(calendar.get("request_end"))
        if req_start.year != req_end.year:
            raise ValueError("cross_year_calendar_requires_split_receipts")
    if any(start <= now < end for _, start, end in intervals):
        raise ValueError("regular_session_active")
    if has_future_receipt:
        day_spans: dict[Any, tuple[datetime, datetime]] = {}
        for day, start, end in intervals:
            first, last = day_spans.get(day, (start, end))
            day_spans[day] = (min(first, start), max(last, end))
        if any(first <= now < last for first, last in day_spans.values()):
            raise ValueError("cross_year_intraday_break_unavailable")
    elapsed = [(day, start) for day, start, _ in intervals if start <= now]
    if not elapsed:
        raise ValueError("reference_session_unavailable")
    reference_date = elapsed[-1][0]
    if source_date != reference_date:
        raise ValueError("reference_date_mismatch")
    first_open = next(start for day, start, _ in intervals if day == reference_date)
    if observed_at < first_open:
        raise ValueError("observation_before_open")
    valid_until = next((start for _, start, _ in intervals if start > now), None)
    if valid_until is None:
        if scheduled_intervals is None:
            raise ValueError("next_open_unavailable")
        if any(start <= now < end for _, start, end in scheduled_intervals):
            raise ValueError("regular_session_active")
        if any(start <= now for _, start, _ in scheduled_intervals):
            raise ValueError("next_open_unavailable")
        valid_until = next((start for _, start, _ in scheduled_intervals if start > now), None)
        if valid_until is None:
            raise ValueError("next_open_unavailable")
    return {
        "market": market,
        "reference_date": reference_date.isoformat(),
        "underlying_observed_at_utc": observed_at.isoformat(),
        "valid_until_utc": valid_until.isoformat(),
        "market_state": market_state,
    }


@dataclass(frozen=True)
class OptionQuoteIntegrityResult:
    """Pure quote-integrity admission and diagnostic verdict."""

    unavailable_reasons: tuple[str, ...] = ()
    diagnostic_flags: tuple[str, ...] = ()
    sync_drift_seconds: float | None = None


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _aware_utc_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def evaluate_option_quote_integrity(
    *,
    option_type: str | None,
    bid: Any,
    ask: Any,
    strike: Any,
    spot: Any,
    price_tick: Any,
    implied_volatility: Any = None,
    market: str | None = None,
    spot_observed_at_utc: Any = None,
    snapshot_received_at_utc: Any = None,
    is_closed_market_reference: bool = False,
    check_iv: bool = False,
    check_intrinsic_lower_bound: bool = True,
    max_sync_drift_seconds: float = OPTION_SPOT_MAX_SYNC_DRIFT_SECONDS,
    min_iv: float = OPTION_IV_MIN_CONSERVATIVE,
    max_iv: float = OPTION_IV_MAX_CONSERVATIVE,
    american_lower_bound_tolerance: float = AMERICAN_INTRINSIC_LOWER_BOUND_TOLERANCE,
) -> OptionQuoteIntegrityResult:
    """Validate executable no-arbitrage bounds, sync drift, and conservative IV bounds.

    Executable upper bounds are checked on ``bid`` (never ``ask``) so wide deep-ITM
    offers are not misclassified as arbitrage violations. American lower bounds keep a
    1% + 1 tick tolerance before rejecting, flagging mild violations diagnostically.
    """

    unavailable: list[str] = []
    diagnostics: list[str] = []

    opt_type = str(option_type or "").strip().lower()
    bid_val = _finite_number(bid)
    ask_val = _finite_number(ask)
    strike_val = _finite_number(strike)
    spot_val = _finite_number(spot)
    tick_val = _finite_number(price_tick)

    if (
        opt_type in {"call", "put"}
        and bid_val is not None
        and bid_val >= 0
        and ask_val is not None
        and ask_val > 0
        and ask_val >= bid_val
        and strike_val is not None
        and strike_val > 0
        and spot_val is not None
        and spot_val > 0
        and tick_val is not None
        and tick_val > 0
    ):
        upper_bound = spot_val if opt_type == "call" else strike_val
        if bid_val > upper_bound + tick_val:
            unavailable.append("option_quote_arbitrage_violation")
        if check_intrinsic_lower_bound:
            intrinsic = (
                max(0.0, spot_val - strike_val)
                if opt_type == "call"
                else max(0.0, strike_val - spot_val)
            )
            if intrinsic > 0:
                hard_floor = intrinsic * (1.0 - float(american_lower_bound_tolerance)) - tick_val
                if ask_val < hard_floor:
                    unavailable.append("option_quote_arbitrage_violation")
                elif ask_val < intrinsic:
                    diagnostics.append("quote_minor_american_bound_flag")

    spot_ts = _aware_utc_datetime(spot_observed_at_utc)
    option_ts = _aware_utc_datetime(snapshot_received_at_utc)
    sync_drift: float | None = None
    if spot_ts is not None and option_ts is not None:
        sync_drift = round(abs((option_ts - spot_ts).total_seconds()), 3)
        if not is_closed_market_reference and sync_drift > float(max_sync_drift_seconds):
            unavailable.append("option_spot_sync_drift_exceeded")

    iv_val = _finite_number(implied_volatility)
    if iv_val is not None and (iv_val < float(min_iv) or iv_val > float(max_iv)):
        if check_iv:
            unavailable.append("iv_evidence_anomalous")
        else:
            diagnostics.append("iv_evidence_anomalous")

    market_code = str(market or "").strip().upper()
    tz = _MARKET_TIMEZONES.get(market_code)
    if tz is not None and not is_closed_market_reference:
        anchor_ts = option_ts or spot_ts
        if anchor_ts is not None:
            local_t = anchor_ts.astimezone(tz).time()
            if _FIRST_30M_OPEN_START <= local_t < _FIRST_30M_OPEN_END:
                diagnostics.append("opening_session_first_30m")

    return OptionQuoteIntegrityResult(
        unavailable_reasons=tuple(dict.fromkeys(unavailable)),
        diagnostic_flags=tuple(dict.fromkeys(diagnostics)),
        sync_drift_seconds=sync_drift,
    )
