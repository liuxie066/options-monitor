"""Closed-market calendar qualification and eligible stock close marks."""

from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo
from datetime import date, datetime, timedelta, timezone
import hashlib
import json

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.money import to_decimal
from domain.domain.option_lifecycle import INSTRUMENT_POLICY_REGISTRY
from domain.domain.symbol_identity import OPTION_CODE_RE, symbol_market, symbol_currency, futu_underlier_code
from domain.domain.lifecycle_timing import effective_intraday_trading_age_seconds, regular_trading_intervals
from domain.domain.option_position_identity import normalize_currency
from domain.domain.performance.models import FXRateFact
from domain.domain.scheduled_calendar_policy import (
    validate_native_future_receipt,
    validate_scheduled_next_year_calendar,
)


def _integer(value, name, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty")
    return value.strip()


def _currency(value):
    return normalize_currency(value, strict=True)


def _nonnegative(value, name):
    result = to_decimal(value, field_name=name)
    if result < 0:
        raise ValueError(f"{name} must be nonnegative")
    return result


def _quote(quote):
    if not isinstance(quote, dict) or not {"bid", "ask"} <= quote.keys():
        raise ValueError("quote requires explicit bid and ask")
    bid, ask = _nonnegative(quote["bid"], "bid"), _nonnegative(quote["ask"], "ask")
    if ask < bid:
        raise ValueError("ask must be >= bid")
    return bid, ask


def _fx_facts(rows):
    facts = [row if isinstance(row, FXRateFact) else FXRateFact(**row) for row in rows]
    seen = {}
    for fact in facts:
        if fact.fact_id in seen and seen[fact.fact_id] != fact.normalized_payload():
            raise ValueError(f"conflicting FX fact: {fact.fact_id}")
        seen[fact.fact_id] = fact.normalized_payload()
    return facts


def trading_calendar_dates(receipt: Any, *, start: date, end: date, allow_empty: bool = False) -> list[str]:
    if not isinstance(receipt, Mapping) or (
        receipt.get("retcode") != 0
        or receipt.get("coverage_complete") is not True
        or receipt.get("pagination_complete") is not True
        or receipt.get("page_count") != 1
    ):
        raise ValueError("calendar receipt incomplete")
    dates: set[str] = set()
    rows = receipt.get("rows")
    if hasattr(rows, "to_dict"):
        rows = rows.to_dict("records")
    if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
        raise ValueError("provider rows invalid")
    for row in rows:
        raw = row.get("time") or row.get("date") or row.get("trade_date")
        kind = str(row.get("trade_date_type") or "").strip().upper()
        if not isinstance(raw, str) or kind not in {"WHOLE", "MORNING", "AFTERNOON"}:
            raise ValueError("calendar row invalid")
        day = date.fromisoformat(raw)
        if day.isoformat() != raw or not start <= day <= end:
            raise ValueError("calendar date outside request")
        dates.add(raw)
    if not dates and not allow_empty:
        raise ValueError("calendar returned no trading dates")
    return sorted(dates)


def _closed_calendar(calendar, market):
    if isinstance(calendar, dict) and calendar.get("schema_version") == "om.legacy-normalized-calendar.v1":
        if (
            set(calendar) != {"schema_version", "snapshot_original", "source_observed_at_utc", "native_receipt_status"}
            or calendar["native_receipt_status"] != "not_retained"
        ):
            raise ValueError("legacy calendar must disclose missing native receipt")
        original = calendar["snapshot_original"]
        if (
            not isinstance(original, dict)
            or set(original) != {"raw_json", "sha256"}
            or not isinstance(original["raw_json"], str)
        ):
            raise ValueError("legacy calendar original missing")
        if hashlib.sha256(original["raw_json"].encode()).hexdigest() != original["sha256"]:
            raise ValueError("legacy calendar original hash differs")
        snapshot = json.loads(original["raw_json"])
        fields = {
            "schema_version",
            "market",
            "market_calendar_version",
            "coverage_start",
            "coverage_end",
            "trading_sessions",
            "observed_at_utc",
            "source_receipt_sha256",
            "content_sha256",
        }
        if (
            not isinstance(snapshot, dict)
            or set(snapshot) != fields
            or snapshot["schema_version"] != "sell_put_top1_market_calendar_snapshot.v2"
            or snapshot["market"] != market
        ):
            raise ValueError("invalid legacy calendar snapshot")
        _text(snapshot["market_calendar_version"], "legacy calendar version")
        if (
            snapshot["observed_at_utc"] != calendar["source_observed_at_utc"]
            or canonical_sha256({k: v for k, v in snapshot.items() if k != "content_sha256"})
            != snapshot["content_sha256"]
        ):
            raise ValueError("legacy calendar content/time differs")
        _text(snapshot["observed_at_utc"], "legacy calendar observed time")
        start, end = (date.fromisoformat(_text(snapshot[k], k)) for k in ("coverage_start", "coverage_end"))
        sessions = snapshot["trading_sessions"]
        if not isinstance(sessions, list) or not sessions:
            raise ValueError("legacy calendar sessions missing")
        days = []
        for row in sessions:
            if (
                not isinstance(row, dict)
                or set(row) != {"trading_date", "trade_date_type"}
                or row["trade_date_type"] not in {"WHOLE", "MORNING", "AFTERNOON"}
            ):
                raise ValueError("invalid legacy calendar session")
            day = date.fromisoformat(_text(row["trading_date"], "legacy trading date"))
            if day.isoformat() != row["trading_date"] or not start <= day <= end:
                raise ValueError("legacy calendar date outside coverage")
            days.append(row["trading_date"])
        if days != sorted(set(days)):
            raise ValueError("legacy calendar dates not ordered and unique")
        # Verify the historical publisher's normalized digest; this is not a provider response.
        normalized = dict(
            schema_version="sell_put_top1_market_calendar_source_receipt.v1",
            source="futu.request_trading_days",
            market=market,
            coverage_start=snapshot["coverage_start"],
            coverage_end=snapshot["coverage_end"],
            trading_sessions=sessions,
        )
        if canonical_sha256(normalized) != snapshot["source_receipt_sha256"]:
            raise ValueError("legacy calendar normalized digest differs")
        return (
            start,
            end,
            calendar["source_observed_at_utc"],
            [dict(time=r["trading_date"], trade_date_type=r["trade_date_type"]) for r in sessions],
        )
    if not isinstance(calendar, dict) or set(calendar) != {"start", "end", "source_observed_at_utc", "receipt"}:
        raise ValueError("invalid closed market calendar")
    start, end = (date.fromisoformat(calendar[k]) for k in ("start", "end"))
    receipt = calendar["receipt"]
    if (
        not isinstance(receipt, dict)
        or type(receipt.get("retcode")) is not int
        or type(receipt.get("page_count")) is not int
    ):
        raise ValueError("invalid closed market calendar receipt")
    days = trading_calendar_dates(receipt, start=start, end=end)
    if len(days) != len(receipt["rows"]):
        raise ValueError("duplicate closed market calendar date")
    return start, end, calendar["source_observed_at_utc"], receipt["rows"]


def _closed_market_observation(carry, market, at_ms):
    if not isinstance(carry, dict) or set(carry) != {"schema_version", "observation_at_ms", "calendars"}:
        raise ValueError("invalid closed market carry schema")
    if carry["schema_version"] != "om.closed-market-carry.v1" or not isinstance(carry["calendars"], dict):
        raise ValueError("invalid closed market carry version/calendars")
    if market not in {"HK", "US"} or market not in carry["calendars"]:
        raise ValueError("closed market calendar missing for asset")
    original = _integer(carry["observation_at_ms"], "carry observation", minimum=1)
    if original >= at_ms:
        raise ValueError("closed market carry must follow original observation")
    start, end, source_time, rows = _closed_calendar(carry["calendars"][market], market)
    known = datetime.fromisoformat(_text(source_time, "calendar observed time").replace("Z", "+00:00"))
    if known.utcoffset() is None or known.timestamp() * 1000 > at_ms:
        raise ValueError("closed market calendar not known at valuation")
    policy = INSTRUMENT_POLICY_REGISTRY[f"{market}:standard_equity_option"]
    zone = ZoneInfo(policy["timezone"])
    observed = datetime.fromtimestamp(original / 1000, zone)
    target = datetime.fromtimestamp(at_ms / 1000, zone).date()
    if not start <= observed.date() < target <= end:
        raise ValueError("closed market calendar coverage insufficient")
    days = [(r.get("time") or r.get("date") or r.get("trade_date")) for r in rows]
    if observed.date().isoformat() not in days or any(
        observed.date().isoformat() < day <= target.isoformat() for day in days
    ):
        raise ValueError("closed market carry crosses a trading day")
    row = next(
        r for r in rows if (r.get("time") or r.get("date") or r.get("trade_date")) == observed.date().isoformat()
    )
    key = (
        "half_trade_session_close"
        if str(row["trade_date_type"]).strip().upper() == "MORNING"
        else "last_trade_session_close"
    )
    close = datetime.combine(observed.date(), datetime.strptime(policy[key], "%H:%M:%S").time(), zone)
    if not close - timedelta(minutes=5) <= observed <= close:
        raise ValueError("closed market carry requires a close observation")
    return original


def _native_calendar_with_cross_year(
    calendar: Any,
    market: str,
) -> tuple[date, date, date, str, dict[str, str], list[tuple[date, datetime, datetime]] | None]:
    """Validate a native v2/intraday calendar, preserving strict v1 boundaries separately."""
    if not isinstance(calendar, dict) or calendar.get("schema_version") is not None:
        raise ValueError("invalid closed market calendar")
    base_keys = {"start", "end", "source_observed_at_utc", "receipt"}
    keys = set(calendar)
    if keys == base_keys:
        start, end, source_time, rows = _closed_calendar(calendar, market)
        if start.year != end.year:
            raise ValueError("cross_year_calendar_requires_split_receipts")
        native_sessions = {
            (r.get("time") or r.get("date") or r.get("trade_date")): str(r["trade_date_type"]).strip().upper()
            for r in rows
        }
        return start, end, end, source_time, native_sessions, None
    if keys not in (
        base_keys | {"future_receipt"},
        base_keys | {"future_receipt", "reviewed_next_year_dataset"},
        base_keys | {"future_receipt", "scheduled_next_year"},
    ):
        raise ValueError("invalid closed market calendar")
    base = {key: calendar[key] for key in base_keys}
    start, current_end, source_time, rows = _closed_calendar(base, market)
    if start.year != current_end.year:
        raise ValueError("cross_year_calendar_first_segment_must_stay_within_single_year")
    native_sessions = {
        (r.get("time") or r.get("date") or r.get("trade_date")): str(r["trade_date_type"]).strip().upper()
        for r in rows
    }
    future_status, future_start, future_end, future_sessions = validate_native_future_receipt(
        future_receipt=calendar["future_receipt"],
        market=market,
        current_end=current_end,
        reviewed_dataset=calendar.get("reviewed_next_year_dataset"),
    )
    if "scheduled_next_year" in calendar:
        if future_status != "empty":
            raise ValueError("scheduled_next_year_requires_empty_future_receipt")
        scheduled_intervals = validate_scheduled_next_year_calendar(
            scheduled=calendar["scheduled_next_year"],
            market=market,
            expected_year=future_start.year,
            expected_request_start=future_start,
            expected_request_end=future_end,
        )
        return start, current_end, future_end, source_time, native_sessions, scheduled_intervals
    if future_status == "rows":
        return start, current_end, future_end, source_time, {**native_sessions, **future_sessions}, None
    return start, current_end, future_end, source_time, native_sessions, None


def completed_stock_close_reference(*, symbol: str, calendar: dict, at_ms: int) -> dict:
    """Latest fully ended daily session and exclusive next-open boundary.

    Reuse native calendar qualification and the same session intervals as
    closed-market candidate references. Lunch is not a completed trading day.
    """
    _integer(at_ms, "at_ms", minimum=1)
    market = symbol_market(symbol)
    if market not in {"HK", "US"} or not isinstance(calendar, dict) or calendar.get("schema_version") is not None:
        raise ValueError("completed_close_requires_native_calendar")
    start, _current_end, coverage_end, source_time, native_sessions, scheduled_intervals = (
        _native_calendar_with_cross_year(calendar, market)
    )
    known = datetime.fromisoformat(_text(source_time, "calendar observed time").replace("Z", "+00:00"))
    if known.utcoffset() is None or known.timestamp() * 1000 > at_ms:
        raise ValueError("completed_close_calendar_in_future")
    now = datetime.fromtimestamp(at_ms / 1000, timezone.utc)
    zone = ZoneInfo(INSTRUMENT_POLICY_REGISTRY[f"{market}:standard_equity_option"]["timezone"])
    today = now.astimezone(zone).date()
    intervals = regular_trading_intervals({
        "request_start": start.isoformat(), "request_end": coverage_end.isoformat(),
        "coverage_complete": True, "pagination_complete": True,
        "sessions": native_sessions,
    }, market=market, source_date=today, current_date=today)
    sessions = {}
    for day, opening, closing in intervals:
        first, last = sessions.get(day, (opening, closing))
        sessions[day] = min(first, opening), max(last, closing)
    if any(first <= now < last for first, last in sessions.values()):
        raise ValueError("completed_close_regular_session_not_ended")
    completed = [(day, last) for day, (_, last) in sessions.items() if last <= now]
    if not completed:
        raise ValueError("completed_close_session_unavailable")
    day, closing = max(completed)
    following = [first for date_, (first, _) in sessions.items() if date_ > day]
    if following:
        next_open = min(following)
    else:
        if scheduled_intervals is None:
            raise ValueError("completed_close_next_open_unavailable")
        scheduled_sessions: dict[date, tuple[datetime, datetime]] = {}
        for sday, opening, sclose in scheduled_intervals:
            first, last = scheduled_sessions.get(sday, (opening, sclose))
            scheduled_sessions[sday] = min(first, opening), max(last, sclose)
        if any(first <= now < last for first, last in scheduled_sessions.values()):
            raise ValueError("completed_close_regular_session_not_ended")
        if any(first <= now for first, _ in scheduled_sessions.values()):
            raise ValueError("completed_close_next_open_unavailable")
        scheduled_following = [first for sday, (first, _) in scheduled_sessions.items() if sday > day]
        if not scheduled_following:
            raise ValueError("completed_close_next_open_unavailable")
        next_open = min(scheduled_following)
    return {"market": market, "session_date": day.isoformat(),
            "effective_at_ms": int(closing.timestamp() * 1000),
            "valid_until_ms": int(next_open.timestamp() * 1000)}


def intraday_trading_age_from_calendar(
    *,
    market: str,
    observed_at_utc: datetime,
    now_utc: datetime,
    calendar: Mapping[str, Any],
    at_ms: int,
) -> float:
    """Validate a native provider calendar receipt and return same-day trading age."""
    _integer(at_ms, "at_ms", minimum=1)
    market_code = str(market or "").strip().upper()
    if market_code not in {"HK", "US"} or not isinstance(calendar, dict) or calendar.get("schema_version") is not None:
        raise ValueError("session_calendar_requires_native_calendar")
    start, current_end, coverage_end, source_time, native_sessions, scheduled_intervals = (
        _native_calendar_with_cross_year(calendar, market_code)
    )
    known = datetime.fromisoformat(_text(source_time, "calendar observed time").replace("Z", "+00:00"))
    if known.utcoffset() is None or known.timestamp() * 1000 > at_ms:
        raise ValueError("session_calendar_in_future")
    native_end = current_end if scheduled_intervals is not None else coverage_end
    normalized_calendar = {
        "request_start": start.isoformat(),
        "request_end": native_end.isoformat(),
        "coverage_complete": True,
        "pagination_complete": True,
        "sessions": native_sessions,
    }
    return effective_intraday_trading_age_seconds(
        market=market_code,
        observed_at_utc=observed_at_utc,
        now_utc=now_utc,
        calendar=normalized_calendar,
    )


def validate_intraday_live_book_calendar(
    *, market: str, market_state: str, observed_at_utc: datetime,
    received_at_utc: datetime, now_utc: datetime, calendar: Mapping[str, Any],
    at_ms: int,
) -> None:
    """Qualify a live-book valuation's session and previous-session trade anchor.

    This valuation-only rule does not relax the trading observation age policy.
    Native sessions, including half days and US DST, are the authority for the
    left-closed, right-open regular-session boundaries.
    """
    _integer(at_ms, "at_ms", minimum=1)
    if market not in {"HK", "US"} or not isinstance(calendar, dict) or calendar.get("schema_version") is not None:
        raise ValueError("session_calendar_requires_native_calendar")
    if market_state not in {"MORNING", "AFTERNOON"}:
        raise ValueError("session_calendar_market_state_invalid")
    for stamp in (observed_at_utc, received_at_utc, now_utc):
        if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
            raise ValueError("session_calendar_timestamp_invalid")
    start, current_end, coverage_end, source_time, native_sessions, scheduled_intervals = (
        _native_calendar_with_cross_year(calendar, market)
    )
    known = datetime.fromisoformat(_text(source_time, "calendar observed time").replace("Z", "+00:00"))
    if known.utcoffset() is None or int(known.timestamp() * 1000) > at_ms:
        raise ValueError("session_calendar_in_future")
    zone = ZoneInfo(INSTRUMENT_POLICY_REGISTRY[f"{market}:standard_equity_option"]["timezone"])
    today = now_utc.astimezone(zone).date()
    native_end = current_end if scheduled_intervals is not None else coverage_end
    intervals = regular_trading_intervals({
        "request_start": start.isoformat(), "request_end": native_end.isoformat(),
        "coverage_complete": True, "pagination_complete": True,
        "sessions": native_sessions,
    }, market=market, source_date=today, current_date=today)
    matching = [(opening, closing) for day, opening, closing in intervals
                if day == today and opening <= received_at_utc < closing
                and opening <= now_utc < closing]
    if not matching:
        raise ValueError("session_calendar_outside_same_regular_segment")
    opening, closing = matching[0]
    if market == "HK":
        opening_local, closing_local = opening.astimezone(zone), closing.astimezone(zone)
        if ((market_state == "MORNING" and (closing_local.hour, closing_local.minute) > (12, 0))
                or (market_state == "AFTERNOON" and (opening_local.hour, opening_local.minute) < (13, 0))):
            raise ValueError("session_calendar_market_state_mismatch")
    previous_days = [day for day, _, _ in intervals if day < today]
    if not previous_days:
        raise ValueError("session_calendar_previous_session_missing")
    previous_day = max(previous_days)
    previous_open = min(opening for day, opening, _ in intervals if day == previous_day)
    if observed_at_utc < previous_open:
        raise ValueError("underlier_trade_anchor_too_old")


def _completed_daily_close_mark(carry: dict, *, symbol: str, at_ms: int) -> dict:
    if set(carry) != {"schema_version", "observation_at_ms", "calendars", "daily_close", "session_observation"}:
        raise ValueError("completed_close_carry_schema_invalid")
    market = symbol_market(symbol)
    if not isinstance(carry["calendars"], dict) or set(carry["calendars"]) != {market}:
        raise ValueError("completed_close_calendar_market_mismatch")
    reference = completed_stock_close_reference(symbol=symbol, calendar=carry["calendars"][market], at_ms=at_ms)
    receipt, observation = carry["daily_close"], carry["session_observation"]
    if not isinstance(receipt, dict) or not isinstance(observation, dict) or not isinstance(receipt.get("request"), dict):
        raise ValueError("completed_close_receipt_schema_invalid")
    request = receipt["request"]
    code = futu_underlier_code(symbol)
    if (receipt.get("source") != "futu.request_history_kline" or request.get("code") != code
            or request.get("ktype") != "K_DAY" or request.get("autype") != "NONE"
            or request.get("start") != reference["session_date"] or request.get("end") != request["start"]
            or type(receipt.get("retcode")) is not int or receipt["retcode"] != 0
            or receipt.get("pagination_complete") is not True or type(receipt.get("page_count")) is not int
            or receipt["page_count"] != 1 or not isinstance(receipt.get("rows"), list)
            or len(receipt["rows"]) != 1):
        raise ValueError("completed_close_receipt_incomplete_or_mismatched")
    received = _integer(receipt.get("received_at_ms"), "close received time", minimum=1)
    if not reference["effective_at_ms"] <= received <= at_ms:
        raise ValueError("completed_close_received_time_invalid")
    # A non-continuous snapshot alone is insufficient (e.g. halt, auction,
    # missing state or future timestamp). It only witnesses a safe closed state;
    # the price itself comes from the completed, unadjusted daily request.
    zone = ZoneInfo(INSTRUMENT_POLICY_REGISTRY[f"{market}:standard_equity_option"]["timezone"])
    next_open = datetime.fromtimestamp(reference["valid_until_ms"] / 1000, zone)
    today = datetime.fromtimestamp(at_ms / 1000, zone).date()
    opening_auction = observation.get("market_state") == "AUCTION" and next_open.date() == today
    if (observation.get("code") != code or observation.get("market") != market
            or observation.get("sec_status") != "NORMAL" or observation.get("suspension") is not False
            or (not opening_auction and observation.get("market_state") not in {
                "CLOSED", "REST", "WAITING_OPEN", "PRE_MARKET_BEGIN", "PRE_MARKET_END",
                "AFTER_HOURS_BEGIN", "AFTER_HOURS_END", "AFTERNOON_END",
                "NIGHT_OPEN", "NIGHT_END", "NIGHT", "OVERNIGHT_BEGIN", "OVERNIGHT_END", "OVERNIGHT"})):
        raise ValueError("completed_close_session_observation_invalid")
    observed = datetime.fromisoformat(str(observation.get("observed_at_utc")).replace("Z", "+00:00"))
    state_received = _integer(observation.get("received_at_ms"), "state received time", minimum=1)
    if (observed.utcoffset() is None or observed.timestamp() * 1000 > state_received
            or state_received > received):
        raise ValueError("completed_close_observation_in_future")
    bar = receipt["rows"][0]
    currency = symbol_currency(symbol)
    if not isinstance(bar, dict) or bar.get("code") != code or (bar.get("currency") and bar["currency"] != currency):
        raise ValueError("completed_close_bar_identity_mismatch")
    label = datetime.fromisoformat(str(bar.get("time_key")))
    label = label.replace(tzinfo=zone) if label.utcoffset() is None else label.astimezone(zone)
    if (label.date().isoformat() != reference["session_date"]
            or label.timestamp() * 1000 > reference["effective_at_ms"]):
        raise ValueError("completed_close_bar_time_invalid")
    price = _nonnegative(bar.get("close"), "daily close")
    if price <= 0 or _integer(carry["observation_at_ms"], "close observation", minimum=1) != reference["effective_at_ms"]:
        raise ValueError("completed_close_price_or_time_invalid")
    return {"symbol": symbol, "currency": currency, "price": str(price),
            "source": receipt["source"], "effective_at_ms": reference["effective_at_ms"],
            "available_at_ms": received, "valid_until_ms": reference["valid_until_ms"]}


def completed_daily_close_market(*, symbol: str, calendar: dict, receipt: dict,
                                 observation: dict, observation_received_at_ms: int, at_ms: int) -> dict:
    """Build, then independently revalidate, a current stock-only close carry.

    Historical effective time and actual source receipt time remain separate;
    v1 archived close observations keep their original stricter contract.
    """
    reference = completed_stock_close_reference(symbol=symbol, calendar=calendar, at_ms=at_ms)
    carry = {"schema_version": "om.closed-market-carry.v2", "observation_at_ms": reference["effective_at_ms"],
             "calendars": {reference["market"]: deepcopy(calendar)}, "daily_close": deepcopy(receipt),
             "session_observation": {**deepcopy(observation), "received_at_ms": observation_received_at_ms}}
    mark = _completed_daily_close_mark(carry, symbol=symbol, at_ms=at_ms)
    result = {"stocks": [mark], "options": [], "fx": [], "closed_market_carry": carry}
    eligible_stock_marks(market=result, at_ms=at_ms)
    return result


def _market(market, at_ms):
    _integer(at_ms, "at_ms", minimum=1)
    carry = market.get("closed_market_carry") if isinstance(market, dict) else None
    fields = {"stocks", "options", "fx"} | ({"closed_market_carry"} if carry is not None else set())
    if not isinstance(market, dict) or set(market) != fields:
        raise ValueError("market must contain exactly stocks/options/fx")
    if any(not isinstance(market[key], list) for key in ("stocks", "options", "fx")):
        raise ValueError("market values must be lists")
    completed_close = isinstance(carry, dict) and carry.get("schema_version") == "om.closed-market-carry.v2"
    if completed_close and (len(market["stocks"]) != 1 or market["options"]):
        raise ValueError("completed_close_requires_one_stock_and_no_options")
    chosen = {}
    for kind, identity in (("stocks", "symbol"), ("options", "contract_id")):
        rows, seen = {}, {}
        fields = {identity, "currency", "source", "effective_at_ms", "available_at_ms", "valid_until_ms"}
        fields |= {"price"} if kind == "stocks" else {"bid", "ask"}
        for raw in market[kind]:
            approximate = isinstance(raw, dict) and raw.get("time_basis") == "received_snapshot"
            if not isinstance(raw, dict) or set(raw) != fields | ({"time_basis"} if approximate else set()):
                raise ValueError(f"invalid {kind} mark schema")
            row = dict(raw)
            row[identity] = _text(row[identity], identity)
            use_at = at_ms
            if carry is not None:
                if kind == "options":
                    contract = OPTION_CODE_RE.fullmatch(row[identity])
                    asset_market = contract["market"] if contract else None
                else:
                    asset_market = symbol_market(row[identity])
                if completed_close:
                    expected = _completed_daily_close_mark(carry, symbol=row[identity], at_ms=at_ms)
                    if raw != expected:
                        raise ValueError("completed_close_mark_differs_from_source")
                else:
                    use_at = _closed_market_observation(carry, asset_market, at_ms)
            row["currency"] = _currency(row["currency"])
            _text(row["source"], "source")
            available, until = (_integer(row[key], key, minimum=1) for key in ("available_at_ms", "valid_until_ms"))
            if approximate:
                if row["effective_at_ms"] is not None or not available <= until <= available + 300_000:
                    raise ValueError("received snapshot requires unknown effective time and at most 300s validity")
                stamp = available
            else:
                stamp = _integer(row["effective_at_ms"], "effective_at_ms", minimum=1)
                if not stamp <= available <= until:
                    raise ValueError("mark times must satisfy effective<=available<=valid_until")
            if kind == "stocks":
                row["price"] = _nonnegative(row["price"], "price")
                prices = (row["price"],)
            else:
                row["bid"], row["ask"] = _quote(row)
                prices = (row["bid"], row["ask"])
                row["price"] = (row["bid"] + row["ask"]) / 2
            key = (row[identity], row["currency"])
            conflict = (*key, stamp)
            if conflict in seen and seen[conflict] != prices:
                raise ValueError(f"conflicting {kind} mark: {key}")
            seen[conflict] = prices
            if available <= use_at <= until:
                previous = rows.get(key)
                if previous is None or (stamp, available, row["source"]) > (
                    previous["available_at_ms"]
                    if previous.get("time_basis") == "received_snapshot"
                    else previous["effective_at_ms"],
                    previous["available_at_ms"],
                    previous["source"],
                ):
                    rows[key] = row
        if carry is not None and any(key[:2] not in rows for key in seen):
            raise ValueError("closed market original mark was not eligible at observation")
        chosen[kind] = rows
    return chosen, _fx_facts(market["fx"])


def eligible_stock_marks(*, market: dict, at_ms: int) -> list[dict]:
    chosen, _ = _market(market, at_ms)
    fields = ("symbol", "currency", "price", "effective_at_ms", "available_at_ms", "valid_until_ms")
    return [
        {key: row[key] for key in (*fields, *(("time_basis",) if "time_basis" in row else ()))}
        for _, row in sorted(chosen["stocks"].items())
    ]


__all__ = [
    "eligible_stock_marks",
    "completed_stock_close_reference",
    "completed_daily_close_market",
    "trading_calendar_dates",
    "intraday_trading_age_from_calendar",
    "validate_intraday_live_book_calendar",
]
