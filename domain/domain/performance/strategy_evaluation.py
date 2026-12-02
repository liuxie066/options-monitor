"""Offline valuation and cash facts on frozen inputs; backtest metrics live in OB."""

from __future__ import annotations

from copy import deepcopy
from collections.abc import Mapping
from typing import Any
from zoneinfo import ZoneInfo
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.fx_quote_policy import CALENDAR_EVIDENCE, quote_quality
from domain.domain.ledger.cash_facts import cash_facts_for_trade_event
from domain.domain.money import quantize_money, to_decimal
from domain.domain.option_lifecycle import INSTRUMENT_POLICY_REGISTRY
from domain.domain.symbol_identity import OPTION_CODE_RE, symbol_market, symbol_currency, futu_underlier_code
from domain.domain.lifecycle_timing import effective_intraday_trading_age_seconds, regular_trading_intervals
from domain.domain.option_position_identity import normalize_currency
from domain.domain.performance.cash_conversion import (
    HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD,
    MARKET_CASH_FX_METHOD,
    cash_conversion_id,
    cash_conversion_identity,
    select_cash_fx_rate,
    validate_observed_cash_conversion,
)
from domain.domain.performance.models import FXRateFact
from domain.domain.performance.period import PeriodWindow

ZERO = Decimal(0)
MODEL = "synthetic_linear_quantity_cost.v1"


class IncompleteCashError(ValueError):
    """Unknown spendable cash: the caller must stop dependent execution."""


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


def _fx_facts(rows):
    facts = [row if isinstance(row, FXRateFact) else FXRateFact(**row) for row in rows]
    seen = {}
    for fact in facts:
        if fact.fact_id in seen and seen[fact.fact_id] != fact.normalized_payload():
            raise ValueError(f"conflicting FX fact: {fact.fact_id}")
        seen[fact.fact_id] = fact.normalized_payload()
    return facts


def _rate(facts, currency, at_ms):
    if currency == "CNY":
        return Decimal(1), None
    selected = select_cash_fx_rate(
        [f for f in facts if f.effective_at_ms <= at_ms and f.observed_at_ms <= at_ms],
        base_currency=currency,
        at_ms=at_ms,
    )
    if selected.fact is None:
        raise IncompleteCashError(f"fx:{currency}:{at_ms}")
    return selected.fact.rate, selected.fact


def _cross_rate(facts, currency, base_currency, at_ms):
    if currency == base_currency:
        return Decimal(1)
    return _rate(facts, currency, at_ms)[0] / _rate(facts, base_currency, at_ms)[0]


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


def completed_stock_close_reference(*, symbol: str, calendar: dict, at_ms: int) -> dict:
    """Latest fully ended daily session and exclusive next-open boundary.

    Reuse native calendar qualification and the same session intervals as
    closed-market candidate references. Lunch is not a completed trading day.
    """
    _integer(at_ms, "at_ms", minimum=1)
    market = symbol_market(symbol)
    if market not in {"HK", "US"} or not isinstance(calendar, dict) or calendar.get("schema_version") is not None:
        raise ValueError("completed_close_requires_native_calendar")
    start, end, source_time, rows = _closed_calendar(calendar, market)
    known = datetime.fromisoformat(_text(source_time, "calendar observed time").replace("Z", "+00:00"))
    if known.utcoffset() is None or known.timestamp() * 1000 > at_ms:
        raise ValueError("completed_close_calendar_in_future")
    now = datetime.fromtimestamp(at_ms / 1000, timezone.utc)
    zone = ZoneInfo(INSTRUMENT_POLICY_REGISTRY[f"{market}:standard_equity_option"]["timezone"])
    today = now.astimezone(zone).date()
    intervals = regular_trading_intervals({
        "request_start": start.isoformat(), "request_end": end.isoformat(),
        "coverage_complete": True, "pagination_complete": True,
        "sessions": {(r.get("time") or r.get("date") or r.get("trade_date")):
                     str(r["trade_date_type"]).strip().upper() for r in rows},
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
    if not following:
        raise ValueError("completed_close_next_open_unavailable")
    return {"market": market, "session_date": day.isoformat(),
            "effective_at_ms": int(closing.timestamp() * 1000),
            "valid_until_ms": int(min(following).timestamp() * 1000)}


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
    start, end, source_time, rows = _closed_calendar(calendar, market_code)
    known = datetime.fromisoformat(_text(source_time, "calendar observed time").replace("Z", "+00:00"))
    if known.utcoffset() is None or known.timestamp() * 1000 > at_ms:
        raise ValueError("session_calendar_in_future")
    normalized_calendar = {
        "request_start": start.isoformat(),
        "request_end": end.isoformat(),
        "coverage_complete": True,
        "pagination_complete": True,
        "sessions": {
            (r.get("time") or r.get("date") or r.get("trade_date")): str(r["trade_date_type"]).strip().upper()
            for r in rows
        },
    }
    return effective_intraday_trading_age_seconds(
        market=market_code,
        observed_at_utc=observed_at_utc,
        now_utc=now_utc,
        calendar=normalized_calendar,
    )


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


def legacy_market(*, market: dict, base_currency: str, at_ms: int) -> dict:
    base_currency = _currency(base_currency)
    chosen, facts = _market(market, at_ms)
    currencies = (
        {base_currency}
        | {f.base_currency for f in facts}
        | {row["currency"] for kind in chosen.values() for row in kind.values()}
    )
    rates, gaps = {}, set()
    for currency in sorted(currencies):
        try:
            rates[currency] = _cross_rate(facts, currency, base_currency, at_ms)
        except IncompleteCashError as exc:
            gaps.add(str(exc))
    return {
        "status": "incomplete" if gaps else "complete",
        "gaps": sorted(gaps),
        "fx_rates": rates,
        "stock_marks": [
            {key: row[key] for key in ("symbol", "currency", "price")} for _, row in sorted(chosen["stocks"].items())
        ],
        "option_marks": [
            {key: row[key] for key in ("contract_id", "currency", "price")}
            for _, row in sorted(chosen["options"].items())
        ],
    }


def decision_exchange_rates(*, fx: list[dict], at_ms: int) -> dict:
    """Project qualified facts using the live legacy scalar arithmetic."""
    _integer(at_ms, "at_ms", minimum=1)
    facts = _fx_facts(fx)
    rates, gaps = {}, set()
    for field, currency in (
        ("usd_per_cny", "USD"),
        ("cny_per_hkd", "HKD"),
    ):
        try:
            rate = float(_rate(facts, currency, at_ms)[0])
            # Live inputs invert the float quote, not its Decimal reciprocal.
            rates[field] = 1.0 / rate if field == "usd_per_cny" else rate
        except IncompleteCashError as exc:
            gaps.add(str(exc))
    return {
        "status": "incomplete" if gaps else "complete",
        "gaps": sorted(gaps),
        "exchange_rates": rates,
    }


class EvaluationBook:
    def __init__(self, annual_rates: dict[str, str | Decimal | None]):
        self.annual_rates = {
            _currency(key): None if value is None else to_decimal(value) for key, value in annual_rates.items()
        }
        self.cash_events = []
        self._last_day = None
        self._last_interest_at = None
        self._dividends = {}
        self._paid = set()

    def accrue_interest(self, *, day: str, at_ms: int, cash: dict[str, Decimal]) -> dict[str, Decimal]:
        current = date.fromisoformat(day)
        _integer(at_ms, "at_ms", minimum=1)
        if self._last_day is not None and current != self._last_day + timedelta(days=1):
            raise ValueError("interest requires consecutive natural days without duplicates")
        if self._last_interest_at is not None and at_ms <= self._last_interest_at:
            raise ValueError("interest times must increase")
        if cash is None or any(value is None for value in cash.values()):
            raise IncompleteCashError("cash_balance_missing")
        balances = {_currency(key): to_decimal(value) for key, value in cash.items()}
        missing = sorted(key for key in balances if self.annual_rates.get(key) is None)
        if missing:
            raise IncompleteCashError("annual_rate:" + ",".join(missing))
        deltas = {key: quantize_money(value * self.annual_rates[key] / 365) for key, value in balances.items()}
        self.cash_events.extend(
            {"id": f"interest:{day}:{key}", "kind": "interest", "at_ms": at_ms, "currency": key, "amount": value}
            for key, value in sorted(deltas.items())
        )
        self._last_day, self._last_interest_at = current, at_ms
        return deltas

    def ex_dividend(self, *, dividend: dict, stocks: dict[tuple[str, str], int], at_ms: int) -> None:
        fields = {
            "dividend_id",
            "symbol",
            "currency",
            "net_per_share",
            "ex_at_ms",
            "pay_at_ms",
            "source",
            "available_at_ms",
        }
        if not isinstance(dividend, dict) or set(dividend) != fields:
            raise ValueError("dividend requires explicit identity, source and times")
        identity = _text(dividend["dividend_id"], "dividend_id")
        symbol, currency = _text(dividend["symbol"], "symbol"), _currency(dividend["currency"])
        _text(dividend["source"], "dividend source")
        ex, pay, available = (
            _integer(dividend[key], key, minimum=1) for key in ("ex_at_ms", "pay_at_ms", "available_at_ms")
        )
        _integer(at_ms, "at_ms", minimum=1)
        if at_ms != ex or pay < ex or available > ex:
            raise ValueError("dividend must be known at ex, recognized exactly at ex and paid no earlier")
        if identity in self._dividends:
            raise ValueError("duplicate dividend_id")
        if dividend["net_per_share"] is None:
            raise IncompleteCashError(f"dividend_net_per_share:{identity}")
        per_share = _nonnegative(dividend["net_per_share"], "net_per_share")
        quantity = _integer(stocks.get((symbol, currency), 0), "dividend quantity")
        self._dividends[identity] = {
            **deepcopy(dividend),
            "currency": currency,
            "amount": quantize_money(per_share * quantity),
        }

    def pay_dividend(self, *, dividend_id: str, at_ms: int) -> dict[str, Decimal]:
        _integer(at_ms, "at_ms", minimum=1)
        if dividend_id not in self._dividends:
            raise ValueError("unknown dividend_id")
        row = self._dividends[dividend_id]
        if at_ms < row["pay_at_ms"]:
            raise ValueError("dividend cannot pay before pay_at_ms")
        if dividend_id in self._paid:
            return {}
        self._paid.add(dividend_id)
        self.cash_events.append(
            {
                "id": f"dividend:{dividend_id}",
                "kind": "dividend",
                "at_ms": at_ms,
                "currency": row["currency"],
                "amount": row["amount"],
            }
        )
        return {row["currency"]: row["amount"]}

    def receivables(self) -> list[dict]:
        return [deepcopy(row) for key, row in sorted(self._dividends.items()) if key not in self._paid]


def _ratios(stock_values, nav):
    valid = nav is not None and nav > 0 and all(value is not None for value in stock_values.values())
    return {
        "overall": sum(stock_values.values(), ZERO) / nav if valid else None,
        "by_symbol": {key: value / nav if valid else None for key, value in sorted(stock_values.items())},
    }


def value_portfolio(
    *,
    point_id: str,
    at_ms: int,
    base_currency: str,
    positions: dict,
    receivables: list[dict],
    market: dict,
    assignment_fees: dict,
) -> dict:
    _text(point_id, "point_id")
    base_currency = _currency(base_currency)
    marks, facts = _market(market, at_ms)
    required = {"cash_by_currency", "stock_positions", "short_option_positions"}
    if not isinstance(positions, dict) or not required <= positions.keys():
        raise ValueError("positions must contain cash, stock and short option snapshots")
    cash = {_currency(key): to_decimal(value) for key, value in positions["cash_by_currency"].items()}
    stock, options = {}, {}
    for row in positions["stock_positions"]:
        key = (_text(row["symbol"], "symbol"), _currency(row["currency"]))
        if key in stock:
            raise ValueError("duplicate stock position")
        stock[key] = _integer(row["quantity"], "stock quantity")
    for row in positions["short_option_positions"]:
        identity = _text(row["contract_id"], "contract_id")
        if identity in options:
            raise ValueError("duplicate option position")
        item = {
            **row,
            "currency": _currency(row["currency"]),
            "strike": _nonnegative(row["strike"], "strike"),
            "contracts": _integer(row["contracts"], "contracts", minimum=1),
            "multiplier": _integer(row["multiplier"], "multiplier", minimum=1),
            "underlying_symbol": _text(row["underlying_symbol"], "underlying_symbol"),
            "option_type": row.get("option_type", "put"),
        }
        if item["option_type"] not in {"put", "call"}:
            raise ValueError("unsupported option_type")
        options[identity] = item
    recv, recv_ids = {}, set()
    for row in receivables:
        identity = _text(row["dividend_id"], "dividend_id")
        if identity in recv_ids:
            raise ValueError("duplicate dividend receivable")
        recv_ids.add(identity)
        currency = _currency(row["currency"])
        recv[currency] = recv.get(currency, ZERO) + _nonnegative(row["amount"], "receivable amount")

    def valuation(balances, shares, contracts):
        gaps, native = set(), {"cash": dict(balances), "stock": {}, "option": {}, "receivable": dict(recv)}
        symbol_native = {}
        for (symbol, currency), quantity in sorted(shares.items()):
            if not quantity:
                continue
            mark = marks["stocks"].get((symbol, currency))
            value = None if mark is None else quantize_money(mark["price"] * quantity)
            if mark is None:
                gaps.add(f"stock_mark:{symbol}:{currency}")
            bucket = native["stock"]
            bucket[currency] = (
                None
                if value is None or (currency in bucket and bucket[currency] is None)
                else (bucket.get(currency, ZERO) + value)
            )
            symbol_native[(symbol, currency)] = value
        for identity, row in sorted(contracts.items()):
            currency = row["currency"]
            mark = marks["options"].get((identity, currency))
            value = None if mark is None else quantize_money(-mark["price"] * row["multiplier"] * row["contracts"])
            if mark is None:
                gaps.add(f"option_mark:{identity}")
            bucket = native["option"]
            bucket[currency] = (
                None
                if value is None or (currency in bucket and bucket[currency] is None)
                else (bucket.get(currency, ZERO) + value)
            )
        rates = {}
        for currency in sorted({key for values in native.values() for key in values}):
            needs_rate = any(values.get(currency) != 0 for values in native.values() if currency in values)
            try:
                rates[currency] = _cross_rate(facts, currency, base_currency, at_ms) if needs_rate else Decimal(1)
            except IncompleteCashError as exc:
                rates[currency] = None
                gaps.add(str(exc))
        components = {}
        for kind, values in native.items():
            components[kind] = (
                None
                if any(value is None or rates[key] is None for key, value in values.items())
                else (quantize_money(sum((value * rates[key] for key, value in values.items()), ZERO)))
            )
        native_assets = {}
        for currency in rates:
            values = [values[currency] for values in native.values() if currency in values]
            native_assets[currency] = None if None in values else quantize_money(sum(values, ZERO))
        components.update(native_assets=native_assets, native_components=native)
        nav = None if gaps else quantize_money(sum((components[key] for key in native), ZERO))
        by_symbol = {}
        for (symbol, currency), value in symbol_native.items():
            converted = None if value is None or rates[currency] is None else quantize_money(value * rates[currency])
            if symbol not in by_symbol:
                by_symbol[symbol] = converted
            else:
                by_symbol[symbol] = (
                    None if converted is None or by_symbol[symbol] is None else by_symbol[symbol] + converted
                )
        return components, nav, by_symbol, gaps

    components, current_nav, current_stocks, gaps = valuation(cash, stock, options)
    scenario_cash, scenario_stock, scenario_options = dict(cash), dict(stock), dict(options)
    cash_delta, stock_delta, removed, scenario_gaps = {}, {}, {}, set()
    for identity, row in sorted(options.items()):
        if row["option_type"] != "put":
            continue
        currency = row["currency"]
        fee = assignment_fees.get(identity)
        if fee is None:
            scenario_gaps.add(f"assignment_fee:{identity}")
            continue
        fee = _nonnegative(fee, "assignment fee")
        quantity = row["contracts"] * row["multiplier"]
        delta = quantize_money(-row["strike"] * quantity - fee)
        cash_delta[currency] = cash_delta.get(currency, ZERO) + delta
        key = (row["underlying_symbol"], currency)
        stock_delta[key] = stock_delta.get(key, 0) + quantity
        scenario_cash[currency] = scenario_cash.get(currency, ZERO) + delta
        scenario_stock[key] = scenario_stock.get(key, 0) + quantity
        del scenario_options[identity]
        removed[identity] = row["contracts"]
    scenario_components, scenario_nav, scenario_stocks, valuation_gaps = valuation(
        scenario_cash, scenario_stock, scenario_options
    )
    scenario_gaps.update(valuation_gaps)
    constraints = [
        {"kind": "insufficient_assignment_cash", "currency": currency, "cash": quantize_money(amount)}
        for currency, amount in sorted(scenario_cash.items())
        if amount < 0
    ]
    if constraints:
        scenario_gaps.add("constraint:insufficient_assignment_cash")
    if scenario_gaps:
        scenario_nav = None
    gaps.update(scenario_gaps)
    nav = None if gaps else current_nav
    return {
        "point_id": point_id,
        "at_ms": at_ms,
        "base_currency": base_currency,
        "status": "incomplete" if gaps else "complete",
        "gaps": sorted(gaps),
        "nav": nav,
        "components": components,
        "current_stock_ratio": _ratios(current_stocks, nav),
        "all_put_stock_ratio": _ratios(scenario_stocks, scenario_nav),
        "scenario": {
            "status": "incomplete" if scenario_gaps else "complete",
            "gaps": sorted(scenario_gaps),
            "nav": scenario_nav,
            "components": scenario_components,
            "cash_delta_by_currency": cash_delta,
            "stock_delta": [
                {"symbol": key[0], "currency": key[1], "quantity": value} for key, value in sorted(stock_delta.items())
            ],
            "removed_option_contracts": removed,
            "constraints": constraints,
        },
    }


def _quote(quote):
    if not isinstance(quote, dict) or not {"bid", "ask"} <= quote.keys():
        raise ValueError("quote requires explicit bid and ask")
    bid, ask = _nonnegative(quote["bid"], "bid"), _nonnegative(quote["ask"], "ask")
    if ask < bid:
        raise ValueError("ask must be >= bid")
    return bid, ask


def close_execution(*, quote: dict, contracts: int, multiplier: int, fee: Decimal, slippage: Decimal) -> dict:
    _integer(contracts, "contracts", minimum=1)
    _integer(multiplier, "multiplier", minimum=1)
    _, ask = _quote(quote)
    fee = quantize_money(_nonnegative(fee, "fee"))
    price = quantize_money(ask + _nonnegative(slippage, "slippage"))
    gross = quantize_money(price * multiplier * contracts)
    return {"price": price, "gross": gross, "cash_delta": quantize_money(-gross - fee)}


def resize_execution(event: dict, targets: list[dict], quantities: int | list[int]) -> tuple[dict | None, list[dict]]:
    original = _integer(event["contracts"], "source contracts", minimum=1)
    fee = None if event["fee"] is None else _nonnegative(event["fee"], "source fee")
    _text(event["event_id"], "event_id")
    kind = event["event_type"]
    actual, rows = deepcopy(event), []
    if kind == "fill":
        if targets:
            raise ValueError("fill targets must be empty")
        quantity = _integer(quantities, "fill quantity")
        if quantity > original:
            raise ValueError("fill quantity exceeds source")
        if not quantity:
            return None, []
        if fee is None:
            raise IncompleteCashError("execution_fee_missing")
        actual["fee"] = quantize_money(fee * quantity / original)
    elif kind in {"expire_worthless", "assignment", "close"}:
        if (
            not isinstance(targets, list)
            or not targets
            or not isinstance(quantities, list)
            or len(targets) != len(quantities)
        ):
            raise ValueError("lifecycle quantities must align with source targets")
        seen, count, total_fee = set(), 0, ZERO
        fees_complete = fee is not None
        for row in targets:
            if set(row) != {"fill_id", "contracts", "option_fee", "stock_fee"}:
                raise ValueError("invalid lifecycle target schema")
            identity = _text(row["fill_id"], "fill_id")
            if identity in seen:
                raise ValueError("duplicate target fill_id")
            seen.add(identity)
            count += _integer(row["contracts"], "target contracts", minimum=1)
            option_fee = None if row["option_fee"] is None else _nonnegative(row["option_fee"], "option_fee")
            stock_fee = None if row["stock_fee"] is None else _nonnegative(row["stock_fee"], "stock_fee")
            if kind != "assignment" and stock_fee not in (None, ZERO):
                raise ValueError("close/expiry stock_fee must be zero")
            fees_complete = fees_complete and option_fee is not None and stock_fee is not None
            total_fee += sum((value for value in (option_fee, stock_fee) if value is not None), ZERO)
        if count != original or (fees_complete and total_fee != fee) or (fee is not None and total_fee > fee):
            raise ValueError("source targets must conserve contracts/fees before resizing")
        for row, quantity in zip(targets, quantities):
            _integer(quantity, "target quantity")
            if quantity > row["contracts"]:
                raise ValueError("target quantity exceeds source")
        quantity = sum(quantities)
        if kind == "assignment":
            shares = _integer(event["stock_quantity"], "stock_quantity", minimum=1)
            principal = to_decimal(event["cash_delta"], field_name="cash_delta")
            if shares % original or principal >= 0:
                raise ValueError("source assignment units/principal invalid")
            if "multiplier" in event and _integer(event["multiplier"], "multiplier", minimum=1) * original != shares:
                raise ValueError("source assignment shares do not conserve contract units")
            if "strike" in event and quantize_money(-_nonnegative(event["strike"], "strike") * shares) != principal:
                raise ValueError("source assignment principal does not conserve contract units")
            actual["stock_quantity"] = shares * quantity // original
            actual["cash_delta"] = quantize_money(principal * quantity / original)
        if not quantity:
            return None, []
        if not fees_complete:
            raise IncompleteCashError("execution_fee_missing")
        for row, actual_quantity in zip(targets, quantities):
            if actual_quantity:
                rows.append(
                    {
                        **deepcopy(row),
                        "contracts": actual_quantity,
                        **{
                            key: quantize_money(to_decimal(row[key]) * actual_quantity / row["contracts"])
                            for key in ("option_fee", "stock_fee")
                        },
                    }
                )
        actual["fee"] = sum((row["option_fee"] + row["stock_fee"] for row in rows), ZERO)
    else:
        raise ValueError("unsupported execution kind")
    actual["contracts"] = quantity
    return actual, rows


def _conversion(cash, facts):
    amount, currency, at_ms = cash.amount, cash.currency, cash.effective_at_ms
    if amount is None or currency is None:
        return None
    if amount == 0:
        rate, fact = None, None
        method, converted, source, source_id = "zero_identity", ZERO, "identity", "zero_identity"
    elif currency == "CNY":
        rate, fact = Decimal(1), None
        method, converted, source, source_id = "cny_identity", amount, "identity", "CNY"
    else:
        try:
            rate, fact = _rate(facts, currency, at_ms)
        except IncompleteCashError:
            return None
        source = str(fact.quality.get("provider_source", fact.source))
        source_id = fact.source_id
        method = (
            MARKET_CASH_FX_METHOD
            if source in {"tencent_quote", "sina_quote"}
            else (HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD)
        )
        converted = quantize_money(amount * rate)
    identity = cash_conversion_identity(
        cash_fact_id=cash.fact_id,
        native_amount=amount,
        native_currency=currency,
        fx_rate=rate,
        amount_cny=converted,
        rate_source_id=source_id,
        effective_at_ms=at_ms,
    )
    result = {
        "schema_version": "cash_conversion.v1",
        "status": "observed",
        **identity,
        "conversion_id": cash_conversion_id(identity),
        "quote_currency": "CNY",
        "method": method,
        "observed_at_ms": at_ms,
        "rate_source": source,
        "evidence_basis": "estimated",
        "model": MODEL,
    }
    if fact is not None:
        result.update(
            rate_timestamp=datetime.fromtimestamp(fact.effective_at_ms / 1000, timezone.utc).isoformat(),
            rate_evidence_fact_id=fact.fact_id,
            rate_observed_at_ms=fact.observed_at_ms,
            source_timestamp_verified=fact.quality.get("source_timestamp_verified"),
            fx_calendar=deepcopy(CALENDAR_EVIDENCE),
            rate_quote_quality=quote_quality(
                datetime.fromtimestamp(fact.effective_at_ms / 1000, timezone.utc),
                at=datetime.fromtimestamp(at_ms / 1000, timezone.utc),
            )[0],
        )
    _, issue = validate_observed_cash_conversion(
        result, cash_fact_id=cash.fact_id, native_amount=amount, native_currency=currency, effective_at_ms=at_ms
    )
    if issue:
        raise ValueError(f"generated conversion invalid: {issue}")
    return result


def bind_cash_conversions(events: list, fx_facts: list[dict]) -> list:
    facts = _fx_facts(fx_facts)
    result = []
    for event in events:
        raw = deepcopy(event.raw_payload)
        conversions = raw.setdefault("cash_conversions", {})
        if not isinstance(conversions, dict):
            raise ValueError("cash_conversions must be a mapping")
        for cash in cash_facts_for_trade_event(event, fee_mode="simulated"):
            if cash.fact_kind not in conversions:
                conversion = _conversion(cash, facts)
                if conversion is not None:
                    conversions[cash.fact_kind] = conversion
        result.append(replace(event, raw_payload=raw))
    return result


def _sealed_cash_fx(row, evidence):
    if evidence is None or not isinstance(evidence.get("cash_conversion"), dict):
        return None, "cash_conversion_provenance_missing"
    try:
        if (
            evidence.get("fact_id") != row["fact_id"]
            or evidence.get("fact_kind") != row["fact_kind"]
            or evidence.get("source_event_id") != row["source_event_id"]
            or type(evidence.get("effective_at_ms")) is not int
            or evidence["effective_at_ms"] != row["effective_at_ms"]
            or _currency(evidence.get("currency")) != _currency(row["currency"])
            or to_decimal(evidence.get("amount")) != to_decimal(row["amount"])
        ):
            return None, "cash_conversion_fact_mismatch"
    except (TypeError, ValueError):
        return None, "cash_conversion_fact_mismatch"
    conversion = evidence["cash_conversion"]
    amount, issue = validate_observed_cash_conversion(
        conversion,
        cash_fact_id=row["fact_id"],
        native_amount=row["amount"],
        native_currency=row["currency"],
        effective_at_ms=row["effective_at_ms"],
    )
    if issue:
        return None, f"cash_conversion_corrupt:{issue}"
    if row.get("cny_amount") is None or amount != to_decimal(row["cny_amount"]):
        return None, "cash_conversion_amount_mismatch"
    fact_id = conversion.get("rate_evidence_fact_id")
    if not isinstance(fact_id, str) or not fact_id.strip():
        return None, "cash_conversion_fx_identity_missing"
    return {
        "rate": to_decimal(conversion["fx_rate"]),
        "fact_id": fact_id,
        "conversion_id": conversion["conversion_id"],
        "envelope": deepcopy(conversion),
    }, None


def convert_option_cashflow(
    *,
    cash_facts: list,
    fx_facts: list[dict],
    base_currency: str,
    period: PeriodWindow,
    native_cashflow: dict | None = None,
    conversion_facts: list[dict] | None = None,
) -> dict:
    base_currency = _currency(base_currency)
    if not isinstance(period, PeriodWindow) or not (
        type(period.effective_start_at_ms) is int
        and type(period.effective_end_exclusive_at_ms) is int
        and 0 <= period.effective_start_at_ms < period.effective_end_exclusive_at_ms
    ):
        raise ValueError("period must be an explicit valid PeriodWindow")
    fx, gaps, links, seen = _fx_facts(fx_facts), set(), [], {}
    evidence = {}
    for fact in conversion_facts if conversion_facts is not None else ():
        identity = _text(fact["fact_id"], "conversion fact_id")
        if identity in evidence and evidence[identity] != fact:
            raise ValueError("conflicting conversion cash fact identity")
        evidence[identity] = fact
    total = ZERO
    selected = [
        row
        for row in cash_facts
        if row["fact_kind"] in {"option_trade_cash_gross", "option_fee_cash"}
        and period.contains(_integer(row["effective_at_ms"], "effective_at_ms", minimum=1))
    ]
    for row in selected:
        identity = _text(row["fact_id"], "fact_id")
        if identity in seen:
            if seen[identity] != row:
                raise ValueError("conflicting cash fact identity")
            continue
        seen[identity] = row
        at_ms = row["effective_at_ms"]
        missing = set(row.get("missing", ())) | set(row.get("cny_missing", ()))
        amount, converted, native_fx, base_fx = row.get("amount"), None, None, None
        currency = row.get("currency")
        if currency is None or amount is None:
            missing.add("native_cash_missing")
        else:
            currency, amount = _currency(currency), to_decimal(amount)
            if not missing:
                if amount == 0:
                    converted = ZERO
                    native_fx = {"method": "zero_identity", "rate": None, "fact_id": None}
                elif currency == base_currency:
                    converted = quantize_money(amount)
                    native_fx = {"method": "same_currency_identity", "rate": Decimal(1), "fact_id": None}
                else:
                    if currency == "CNY":
                        native_fx = {"method": "cny_identity", "rate": Decimal(1), "fact_id": None}
                    else:
                        native_fx, issue = _sealed_cash_fx(row, evidence.get(identity))
                        if issue:
                            missing.add(issue)
                    try:
                        cny = amount if currency == "CNY" else row.get("cny_amount")
                        if cny is None:
                            missing.add("cash_conversion_missing")
                        elif not missing:
                            base_rate, base_fact = _rate(fx, base_currency, at_ms)
                            base_fx = {"rate": base_rate, "fact_id": base_fact.fact_id if base_fact else None}
                            converted = quantize_money(to_decimal(cny) / base_rate)
                    except IncompleteCashError as exc:
                        missing.add(str(exc))
        gaps.update(f"{identity}:{reason}" for reason in missing)
        link = {
            "fact_id": identity,
            "effective_at_ms": at_ms,
            "currency": currency,
            "amount": amount,
            "base_amount": converted,
            "gaps": sorted(missing),
            "native_fx": native_fx,
            "base_fx": base_fx,
        }
        links.append(link)
        if converted is not None:
            total += converted
    native = native_cashflow
    if native is None:
        gaps.add("native_reduction_missing")
    else:
        if native.get("fact_count") != len(seen):
            gaps.add("native_reduction_window_mismatch")
        if native.get("status") not in {"observed", "estimated"}:
            gaps.add("native_reduction_incomplete")
        gaps.update(native.get("missing", ()))
    return {
        "status": "incomplete" if gaps else "estimated",
        "amount": None if gaps else quantize_money(total),
        "base_currency": base_currency,
        "by_currency": deepcopy(native["by_currency"]) if native else {},
        "gaps": sorted(gaps),
        "links": links,
        "model": MODEL,
    }


__all__ = [
    "EvaluationBook",
    "IncompleteCashError",
    "value_portfolio",
    "convert_option_cashflow",
    "bind_cash_conversions",
    "legacy_market",
    "eligible_stock_marks",
    "completed_stock_close_reference",
    "completed_daily_close_market",
    "resize_execution",
    "close_execution",
]
