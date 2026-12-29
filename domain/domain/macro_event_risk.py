"""Pure, advisory macro-event context; never participates in strategy decisions."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import math
from typing import Any
from zoneinfo import ZoneInfo

_US_TZ = ZoneInfo("America/New_York")

from domain.domain.cash_secured_utils import normalize_cash_secured_total_by_ccy
from domain.domain.close_advice import CLOSE_POLICY_VERSIONS, has_complete_close_metrics
from domain.domain.risk_capacity import compute_short_put_cash_secured
from domain.domain.symbol_identity import canonical_symbol, symbol_market

DEFAULTS = {
    "near_expiry_days": 7, "critical_expiry_days": 3, "near_strike_rel_pct": 0.05,
    "profit_lock_hint_min_capture": 0.70, "coverage_buffer_ratio_min": 1.05,
    "include_hk_fomc_pre_notice": False,
}
_QUOTE_FLAGS = frozenset({
    "missing_quote", "missing_bid", "missing_ask", "missing_bid_ask", "invalid_bid",
    "invalid_ask", "invalid_bid_ask", "required_data_missing_expiration",
    "required_data_missing_contract", "required_data_fetch_error",
    "required_data_fetch_error_rate_limit", "required_data_fetch_skipped_non_futu_source",
    "close_advice_plan_unavailable", "required_data_position_not_planned",
    "required_data_symbol_config_missing", "required_data_symbol_source_unsupported",
    "required_data_route_conflict", "required_data_symbol_not_planned",
    "required_data_snapshot_unavailable", "opend_fetch_error", "opend_fetch_no_usable_quote",
    "spread_too_wide", "invalid_spread",
})


def normalize_strike_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    try:
        number = Decimal(str(value).strip())
        return format(number.normalize(), "f") if number.is_finite() else ""
    except (InvalidOperation, ValueError):
        return ""


def candidate_match_key(row: Mapping[str, Any], *, include_contract: bool = True) -> tuple[str, ...]:
    symbol = canonical_symbol(row.get("symbol")) or str(row.get("symbol") or "").strip().upper()
    contract = str(row.get("contract_symbol") or "").strip().upper()
    expiration = str(row.get("expiration") or "").strip()
    strike = normalize_strike_text(row.get("strike"))
    return (symbol, contract, expiration, strike) if include_contract and contract else (symbol, expiration, strike)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _flags(row: Mapping[str, Any]) -> set[str]:
    value = row.get("data_quality_flags") or []
    if isinstance(value, str):
        return {part.strip() for part in value.replace(";", ",").replace("|", ",").split(",") if part.strip()}
    return set(value)


def _priced(row: Mapping[str, Any]) -> bool:
    flags = _flags(row)
    return (row.get("quote_status") == "priced" and row.get("evaluation_status") == "priced"
            and row.get("decision_evidence_status") == "complete"
            and not flags.intersection(_QUOTE_FLAGS)
            and not any(word in flag for flag in flags for word in ("stale", "mismatch", "misalign")))


def _spot(row: Mapping[str, Any]) -> float | None:
    basis = row.get("decision_basis")
    valid = _priced(row) or (
        row.get("quote_status") == "not_evaluable"
        and basis in {"close_advice_disabled", "position_advice_plugin_unavailable"}
        and _flags(row) == {basis}
    ) or (
        row.get("position_lifecycle_state") == "expiry_day"
        and row.get("quote_status") == "not_required" and basis == "expiry_day_lifecycle"
        and _flags(row) == {"expiry_day_lifecycle"}
    )
    spot = _number(row.get("spot"))
    return spot if valid and spot is not None and spot > 0 else None


def _residual(row: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
    if (not _priced(row) or not has_complete_close_metrics(dict(row))
            or ("assessment_mode" in row and row["assessment_mode"] != "current")
            or str(row.get("policy_version") or "").strip() not in CLOSE_POLICY_VERSIONS.values()):
        return {"status": "unavailable", "reason": "close_advice_metrics_unavailable"}
    capture = _number(row.get("net_capture_ratio"))
    state = row.get("recommendation_state")
    status = "close_recommended" if state == "close" else (
        "thin_residual_hint" if state == "hold" and capture is not None
        and capture >= config["profit_lock_hint_min_capture"] else "normal")
    return {"status": status, "recommendation_state": state, "net_capture_ratio": capture,
            "remaining_max_annualized_return": _number(row.get("remaining_max_annualized_return")),
            "all_in_close_cost": _number(row.get("all_in_close_cost"))}


def _active_events(calendar: Mapping[str, Any], now: datetime, market: str,
                   market_date: str, config: Mapping[str, Any]) -> list[dict[str, Any]]:
    result = []
    for event in calendar.get("events") or []:
        scheduled = datetime.fromisoformat(str(event["scheduled_at_utc"]).replace("Z", "+00:00"))
        event_date = scheduled.astimezone(_US_TZ).date().isoformat()
        stage = None
        if market == "US":
            if market_date == event.get("pre_t1_market_date") and now < scheduled:
                stage = "pre_t1"
            elif (event.get("event_code") == "fomc_rate_decision" and market_date == event_date
                  and now < scheduled):
                stage = "pre_day"
        elif (market == "HK" and config["include_hk_fomc_pre_notice"]
              and event.get("event_code") == "fomc_rate_decision"
              and market_date == event.get("hk_pre_market_date") and now < scheduled):
            stage = "pre_hk_session"
        if stage:
            result.append({**event, "event_market_date": event_date, "stage": stage,
                           "severity": event.get("severity", "tier_1"),
                           "event_timezone": event.get("event_timezone", "America/New_York")})
    return result


def _put_notional(positions: Sequence[Mapping[str, Any]]) -> tuple[dict[str, float], bool]:
    amounts: dict[str, float] = {}
    unknown = False
    for pos in positions:
        if pos.get("status") != "open" or pos.get("option_type") != "put" or pos.get("side") != "short":
            continue
        amount = compute_short_put_cash_secured(contracts_open=pos.get("contracts_open"),
            contracts_total=pos.get("contracts"), cash_secured_amount=pos.get("cash_secured_amount"),
            strike=pos.get("strike"), multiplier=pos.get("multiplier"))
        currency = str(pos.get("currency") or "").upper()
        if amount is None or not math.isfinite(amount) or not currency:
            unknown = True
        else:
            amounts[currency] = amounts.get(currency, 0.0) + amount
    return amounts, unknown


def _assignment(positions: Sequence[Mapping[str, Any]], portfolio: Mapping[str, Any],
                funds: Mapping[str, Any], config: Mapping[str, Any], *, unknown: bool,
                option: Mapping[str, Any]) -> dict[str, Any]:
    near_secured, near_unknown = _put_notional(positions)
    if "cash_secured_total_by_ccy" in option:
        raw = option["cash_secured_total_by_ccy"]
        invalid = not isinstance(raw, Mapping) or any(
            _number(value) is None or _number(value) < 0 for value in raw.values())
        secured = normalize_cash_secured_total_by_ccy({"cash_secured_total_by_ccy": dict(raw)}) if not invalid else {}
        unknown = unknown or invalid
    else:
        # Pending settlement still locks collateral, even when excluded from active exposure.
        secured, full_unknown = _put_notional(option.get("open_positions_min") or [])
        unknown = unknown or full_unknown
    base = {"near_expiry_put_notional_by_currency": near_secured}
    if (unknown or near_unknown or funds.get("cash_total_reliable") is not True
            or funds.get("option_opening_reliable") is not True):
        return {**base, "status": "unavailable", "reason": "assignment_cash_unavailable"}
    secured = {ccy: value for ccy, value in secured.items() if value > 0}
    if not secured:
        return {**base, "status": "not_applicable"}
    cash = portfolio.get("cash_by_currency") or {}
    ratios = {ccy: (_number(cash.get(ccy, 0.0)) or 0.0) / value for ccy, value in secured.items()}
    opening_by_ccy = funds.get("option_opening_available_by_currency") or {}
    opening = _number(funds.get("option_opening_available_cny"))
    if (all(ratio >= config["coverage_buffer_ratio_min"] and ccy in opening_by_ccy
            for ccy, ratio in ratios.items())
            and all(_number(value) is not None and _number(value) >= 0 for value in opening_by_ccy.values())
            and (funds.get("option_opening_available_cny") is None or (opening is not None and opening >= 0))):
        return {**base, "status": "covered", "effective_coverage_ratio": min(ratios.values())}
    total = _number(funds.get("cash_secured_total_cny"))
    if opening is None or total is None or total <= 0:
        return {**base, "status": "unavailable", "reason": "cross_currency_fx_unavailable",
                "cny_summary_status": "fx_unavailable"}
    ratio = (opening + total) / total
    return {**base, "status": "covered_via_fx" if opening >= 0 and ratio >= config["coverage_buffer_ratio_min"]
            else "tight_or_deficit", "effective_coverage_ratio": ratio,
            "effective_ratio_cny": ratio, "cny_summary_status": "available"}


def _short_call(option: Mapping[str, Any], portfolio: Mapping[str, Any], market: str) -> dict[str, Any]:
    unavailable = option.get("locked_shares_unavailable_by_symbol") or {}
    if option.get("locked_shares_status") != "available" or any(symbol_market(s) == market for s in unavailable):
        return {"status": "unavailable", "reason": "locked_shares_unavailable"}
    locked = {canonical_symbol(s) or s: v for s, v in (option.get("locked_shares_by_symbol") or {}).items()
              if symbol_market(s) == market and (_number(v) or 0) > 0}
    if not locked:
        return {"status": "not_applicable"}
    authority = portfolio.get("capacity_authority") or {}
    snapshot = portfolio.get("position_snapshot_input") or {}
    scope = snapshot.get("scope") or {}
    quality = snapshot.get("quality") or {}
    if (authority.get("status") != "available" or str(authority.get("market") or "").upper() != market
            or snapshot.get("completeness") != "complete" or quality.get("status") != "ready"
            or snapshot.get("errors") or scope.get("filtered")
            or market not in {str(m).upper() for m in scope.get("markets") or []}):
        return {"status": "unavailable", "reason": "stock_snapshot_unavailable"}
    stocks = {canonical_symbol(s) or s: row for s, row in (portfolio.get("stocks_by_symbol") or {}).items()}
    oversubscribed = []
    for symbol, shares in locked.items():
        stock = stocks.get(symbol)
        if stock is None:
            oversubscribed.append(symbol)
            continue
        eligible = _number(stock.get("eligible_underlying_shares"))
        if stock.get("capacity_authority_status") != "available" or eligible is None:
            return {"status": "unavailable", "reason": "stock_capacity_unavailable"}
        if eligible < shares:
            oversubscribed.append(symbol)
    return {"status": "oversubscribed" if oversubscribed else "covered", "symbols": sorted(oversubscribed)}


def evaluate_macro_risk(*, calendar: Mapping[str, Any], now_utc: datetime, market: str,
                        market_trading_date: str, option_positions_context: Mapping[str, Any] | None,
                        portfolio_context: Mapping[str, Any] | None, funds: Mapping[str, Any],
                        close_rows: Sequence[Mapping[str, Any]], candidates: Mapping[str, Any],
                        config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate frozen inputs without mutating strategy, input records or delivery state."""
    settings = {**DEFAULTS, **(config or {})}
    market = market.upper()
    current = _date(market_trading_date)
    status, reason = "ready", "ok"
    if not calendar or calendar.get("schema_version") != "macro_scheduled_calendar.v1":
        status, reason = "unavailable", "macro_calendar_unavailable"
    elif current is None:
        status, reason = "unavailable", "market_trading_date_unavailable"
    elif market_trading_date < str(calendar.get("coverage_start") or ""):
        status, reason = "unavailable", "macro_calendar_not_yet_effective"
    elif market_trading_date > str(calendar.get("coverage_end") or ""):
        status, reason = "unavailable", "macro_calendar_expired"
    events = _active_events(calendar, now_utc, market, market_trading_date, settings) if status == "ready" else []
    result: dict[str, Any] = {"schema_version": "macro_risk_context.v1", "status": status,
        "reason_code": reason, "gaps": [] if status == "ready" else [reason], "market": market,
        "market_trading_date": market_trading_date, "calendar_version": calendar.get("dataset_version", calendar.get("calendar_version", calendar.get("schema_version"))),
        "active_events": events, "candidate_guidance": {"sell_put": []}}
    option = option_positions_context
    exposure: dict[str, Any] = {"status": "unavailable", "exposed_position_count": None,
        "exposed_positions": [], "unclassified_positions": [], "excluded_settlement_pending_count": 0,
        "confirmed_empty": False, "active_position_count": None,
        "assignment_coverage": {"status": "unavailable", "reason": "option_positions_context_unavailable"},
        "short_call_coverage": {"status": "unavailable", "reason": "option_positions_context_unavailable"},
        "margin_exposure": {"status": "not_observed", "reason": "broker_margin_fields_not_ingested"}}
    result["portfolio_exposure"] = exposure
    if isinstance(option, Mapping) and option.get("context_status") == "available" and not (option.get("ledger") or {}).get("fail_closed"):
        rows = {str(row.get("position_lot_id") or ""): row for row in close_rows}
        active = []
        near_positions = []
        exposed = []
        unknown = []
        excluded = 0
        for pos in option.get("open_positions_min") or []:
            if symbol_market(pos.get("symbol")) != market or pos.get("status") != "open":
                continue
            if pos.get("side") != "short" or pos.get("option_type") not in {"put", "call"}:
                active.append(pos)
                continue
            lot = str(pos.get("lot_id") or "")
            row = rows.get(lot, {})
            conflict = pos.get("lifecycle_state") == "conflict" or pos.get("reason_state") == "conflict"
            contracts = _number(pos.get("contracts_open")) or 0
            reserved = _number((pos.get("reserved_contracts_by_lot") or {}).get(lot)) or 0
            if not conflict and ((contracts > 0 and reserved >= contracts) or row.get("position_lifecycle_state") == "settlement_pending"):
                excluded += 1
                continue
            active.append(pos)
            expiration = _date(pos.get("expiration_ymd"))
            if expiration is None or conflict:
                unknown.append({"lot_id": lot, "symbol": pos.get("symbol"), "reason": "lifecycle_conflict" if conflict else "expiration_unavailable"})
                continue
            crossing = next((event for event in events if 0 <= (expiration - date.fromisoformat(event["event_market_date"])).days <= settings["near_expiry_days"]), None)
            if crossing is None:
                continue
            near_positions.append(pos)
            spot = _spot(row)
            strike = _number(pos.get("strike"))
            distance = (spot - strike) / strike if spot is not None and strike is not None and strike > 0 else None
            residual = _residual(row, settings)
            dte = (expiration - current).days
            itm = distance is not None and (distance < 0 if pos["option_type"] == "put" else distance > 0)
            pressure = (0 <= dte <= settings["critical_expiry_days"] or itm
                or (distance is not None and abs(distance) <= settings["near_strike_rel_pct"])
                or (residual.get("net_capture_ratio") is not None and residual["net_capture_ratio"] >= settings["profit_lock_hint_min_capture"]))
            exposed.append({"lot_id": lot, "symbol": canonical_symbol(pos.get("symbol")) or pos.get("symbol"),
                "option_type": pos["option_type"], "strike": normalize_strike_text(pos.get("strike")),
                "expiration": expiration.isoformat(), "dte": dte,
                "days_after_event": (expiration - date.fromisoformat(crossing["event_market_date"])).days,
                "event_id": crossing.get("event_id"), "spot": spot, "strike_distance_rel": distance,
                "strike_proximity": "unavailable" if distance is None else "itm" if itm else "near" if abs(distance) <= settings["near_strike_rel_pct"] else "far",
                "residual_value": residual, "pressure": pressure})
        exposure.update(confirmed_empty=not active, active_position_count=len(active), status="partial" if unknown and exposed else "unavailable" if unknown else "ready",
            exposed_position_count=len(exposed), exposed_positions=exposed, unclassified_positions=unknown,
            excluded_settlement_pending_count=excluded,
            assignment_coverage=_assignment(near_positions, portfolio_context or {}, funds, settings, unknown=bool(unknown), option=option),
            short_call_coverage=_short_call(option, portfolio_context or {}, market))
    else:
        exposure["reason"] = "option_positions_context_unavailable"
    tight = exposure["assignment_coverage"]["status"] == "tight_or_deficit"
    if events:
        for candidate in candidates.get("sell_put") or []:
            if symbol_market(candidate.get("symbol")) != market:
                continue
            expiration = _date(candidate.get("expiration"))
            crossing = next((event for event in events if expiration is not None and 0 <= (expiration - date.fromisoformat(event["event_market_date"])).days <= settings["near_expiry_days"]), None)
            event = crossing or events[0]
            result["candidate_guidance"]["sell_put"].append({
                "symbol": canonical_symbol(candidate.get("symbol")) or str(candidate.get("symbol") or "").strip().upper(),
                "contract_symbol": str(candidate.get("contract_symbol") or "").strip().upper(),
                "expiration": str(candidate.get("expiration") or "").strip(), "strike": normalize_strike_text(candidate.get("strike")),
                "days_after_event": (expiration - date.fromisoformat(event["event_market_date"])).days if expiration else None,
                "short_expiry_crossing": crossing is not None, "cash_tight": tight, "event_id": event.get("event_id"),
                "expiration_status": "available" if expiration else "unavailable"})
    return result
