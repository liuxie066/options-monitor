"""Read-only upcoming ex-dividend lookup reusing FutuGateway.get_rehab.

Scope is intentionally narrow: queried only for symbols with open Short Call
positions. Coverage is explicitly labeled ``announced_only_unverified_forward``
and fails closed on provider errors without inventing dividend events.
"""

from __future__ import annotations

from datetime import date
import math
from numbers import Real
from typing import Any, Callable, Iterable, Mapping

from domain.domain.symbol_identity import canonical_symbol, futu_underlier_code, symbol_market

EX_DIVIDEND_COVERAGE = "announced_only_unverified_forward"
_MARKET_CURRENCY = {"US": "USD", "HK": "HKD"}


def _finite_positive(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Real):
        num = float(value)
        return num if math.isfinite(num) and num > 0 else None
    if isinstance(value, str) and value.strip():
        try:
            num = float(value.strip())
        except ValueError:
            return None
        return num if math.isfinite(num) and num > 0 else None
    return None


def _extract_rows(payload: Any) -> list[dict[str, Any]]:
    if payload is None:
        return []
    if hasattr(payload, "to_dict"):
        try:
            records = payload.to_dict("records")
            if isinstance(records, list):
                return [dict(item) for item in records if isinstance(item, Mapping)]
        except Exception:
            return []
    if isinstance(payload, list):
        return [dict(item) for item in payload if isinstance(item, Mapping)]
    return []


def _parse_iso_date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _extract_cash_dividend(row: Mapping[str, Any]) -> float | None:
    for key in ("per_cash_div", "cash_div", "dividend", "expected_dividend"):
        val = _finite_positive(row.get(key))
        if val is not None:
            return val
    return None


def fetch_upcoming_ex_dividends(
    *,
    symbols: Iterable[str],
    market_dates: Mapping[str, date],
    gateway: Any,
    rate_limited_call: Callable[[str, Callable[[], Any]], Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch upcoming announced cash ex-dividends via ``gateway.get_rehab`` for held Short Call symbols.

    Returns a mapping ``symbol -> {"status": "checked_announced_only" | "unavailable",
    "coverage": "announced_only_unverified_forward", "events": [...], "error": ...}``.
    """

    results: dict[str, dict[str, Any]] = {}
    if gateway is None or not hasattr(gateway, "get_rehab"):
        for raw_symbol in symbols:
            sym = canonical_symbol(raw_symbol) or str(raw_symbol or "").strip().upper()
            if sym:
                results[sym] = {
                    "status": "unavailable",
                    "coverage": EX_DIVIDEND_COVERAGE,
                    "events": [],
                    "error": "rehab_gateway_unavailable",
                }
        return results

    seen: set[str] = set()
    for raw_symbol in symbols:
        sym = canonical_symbol(raw_symbol) or str(raw_symbol or "").strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        market = str(symbol_market(sym) or "").strip().upper()
        currency = _MARKET_CURRENCY.get(market, "")
        as_of = market_dates.get(market)
        code = futu_underlier_code(sym)
        if not code or not currency or as_of is None:
            results[sym] = {
                "status": "unavailable",
                "coverage": EX_DIVIDEND_COVERAGE,
                "events": [],
                "error": "unsupported_market_or_symbol",
            }
            continue
        try:
            if rate_limited_call is not None:
                payload = rate_limited_call("rehab", lambda c=code: gateway.get_rehab(code=c))
            else:
                payload = gateway.get_rehab(code=code)
            raw_rows = _extract_rows(payload)
        except Exception as exc:
            results[sym] = {
                "status": "unavailable",
                "coverage": EX_DIVIDEND_COVERAGE,
                "events": [],
                "error": f"{type(exc).__name__}: {exc}",
            }
            continue

        events: list[dict[str, Any]] = []
        for row in raw_rows:
            ex_day = _parse_iso_date(row.get("ex_div_date"))
            div_amt = _extract_cash_dividend(row)
            if ex_day is None or div_amt is None or ex_day < as_of:
                continue
            row_currency = str(row.get("currency") or currency).strip().upper() or currency
            events.append(
                {
                    "symbol": sym,
                    "code": code,
                    "ex_div_date": ex_day.isoformat(),
                    "expected_dividend": round(div_amt, 6),
                    "currency": row_currency,
                    "coverage": EX_DIVIDEND_COVERAGE,
                    "source": "opend.get_rehab",
                }
            )
        events.sort(key=lambda item: item["ex_div_date"])
        results[sym] = {
            "status": "checked_announced_only",
            "coverage": EX_DIVIDEND_COVERAGE,
            "events": events,
            "error": None,
        }
    return results


__all__ = [
    "EX_DIVIDEND_COVERAGE",
    "fetch_upcoming_ex_dividends",
]
