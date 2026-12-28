"""Unified pure-domain cash occupancy projection and single-currency isolation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import math
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

from domain.domain.cash_secured_utils import (
    cash_secured_unavailable_for_cash_snapshot,
    normalize_cash_secured_by_symbol_by_ccy,
    normalize_cash_secured_total_by_ccy,
    normalize_symbol,
)
from domain.domain.expiration_dates import MARKET_TIMEZONES
from domain.domain.lifecycle_timing import settlement_deadline_for_trading_day
from domain.domain.option_position_identity import normalize_currency
from domain.domain.symbol_identity import symbol_market

CASH_OCCUPANCY_SCHEMA_VERSION = "cash_occupancy_projection.v1"
SUPPORTED_OCCUPANCY_CURRENCIES = frozenset({"CNY", "HKD", "USD"})
_EPS = 1e-6
_MAX_CALENDAR_LOOKAHEAD_DAYS = 30
_REASON_PRIORITY = (
    "settlement_evidence_deadline_elapsed",
    "lifecycle_timing_policy_unavailable",
    "target_lot_quantity_drift",
    "reservation_target_overlap",
    "close_reason_pending",
    "awaiting_settlement_evidence",
    "terminal_evidence_partial",
)

MarketDayStatusFn = Callable[[str, date], str]


@dataclass(frozen=True)
class CashSecuredAvailability:
    scope_status: str  # "available" | "partial" | "unavailable"
    global_reason: str | None
    blocked_currencies: tuple[str, ...]
    unavailable_by_symbol: dict[str, str]
    unavailable_by_ccy: dict[str, list[str]]
    blocked_symbols_by_ccy: dict[str, dict[str, str]]


@dataclass(frozen=True)
class CashOccupancyProjection:
    schema_version: str
    account: str | None
    scope_status: str  # "available" | "partial" | "unavailable"
    global_unavailable_reason: str | None
    blocked_currencies: tuple[str, ...]
    available_currencies: tuple[str, ...]
    by_currency: dict[str, dict[str, Any]]
    pending_reservations: list[dict[str, Any]]
    confirmed_by_currency: dict[str, float]
    pending_reserved_cap_by_currency: dict[str, float]
    conservative_available_by_currency: dict[str, float]
    unavailable_by_symbol: dict[str, str]
    unavailable_by_ccy: dict[str, list[str]]
    assigned_reserved_by_currency: dict[str, float] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.assigned_reserved_by_currency is None:
            object.__setattr__(self, "assigned_reserved_by_currency", {})

    @property
    def has_pending_reservations(self) -> bool:
        return bool(self.pending_reservations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "account": self.account,
            "scope_status": self.scope_status,
            "global_unavailable_reason": self.global_unavailable_reason,
            "blocked_currencies": list(self.blocked_currencies),
            "available_currencies": list(self.available_currencies),
            "by_currency": {
                ccy: dict(entry)
                for ccy, entry in sorted(self.by_currency.items())
            },
            "pending_reservations": [dict(item) for item in self.pending_reservations],
            "has_pending_reservations": self.has_pending_reservations,
            "confirmed_by_currency": dict(sorted(self.confirmed_by_currency.items())),
            "pending_reserved_cap_by_currency": dict(
                sorted(self.pending_reserved_cap_by_currency.items())
            ),
            "assigned_reserved_by_currency": dict(
                sorted(self.assigned_reserved_by_currency.items())
            ),
            "conservative_available_by_currency": dict(
                sorted(self.conservative_available_by_currency.items())
            ),
            "unavailable_by_symbol": dict(sorted(self.unavailable_by_symbol.items())),
            "unavailable_by_ccy": {
                ccy: list(symbols)
                for ccy, symbols in sorted(self.unavailable_by_ccy.items())
            },
        }


def _norm_currency(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    if not text:
        return ""
    if text == "RMB":
        return "CNY"
    return normalize_currency(text) or text


def _finite_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value):
        return None
    return value


def _positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value > 0 else None


def _weekday_market_day_status(_market: str, day: date) -> str:
    return "closed" if day.weekday() >= 5 else "regular"


def _coerce_utc(now_utc: datetime | None) -> datetime | None:
    if now_utc is None:
        return None
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _select_primary_reason(reason_codes: Iterable[str]) -> str:
    cleaned = [str(code).strip() for code in reason_codes if str(code or "").strip()]
    if not cleaned:
        return "option_close_settlement_pending"
    for preferred in _REASON_PRIORITY:
        if preferred in cleaned:
            return preferred
    return sorted(set(cleaned))[0]


def resolve_pending_next_check_time(
    *,
    origin_market: str,
    expiration_ymd: str | None = None,
    timing_policy_hash: str | None = None,
    pending_until_ms: int | None = None,
    lifecycle_state: str | None = None,
    now_utc: datetime | None = None,
    market_day_status_fn: MarketDayStatusFn | None = None,
) -> dict[str, Any]:
    """Resolve the origin market's next settlement confirmation check time.

    Pure display/guidance helper: never modifies #1064/#1065 release gates and
    never uses early-assignment review_after_ms.
    """
    market = str(origin_market or "").strip().upper()
    tz_name = MARKET_TIMEZONES.get(market)
    pending_ms = _positive_int(pending_until_ms)
    has_policy = bool(str(timing_policy_hash or "").strip())

    next_check_ms: int | None = None
    source = "unavailable"

    if has_policy and pending_ms is not None:
        next_check_ms = pending_ms
        source = "lifecycle_timing_policy"
    elif market in {"US", "HK"} and str(expiration_ymd or "").strip():
        try:
            exp_date = date.fromisoformat(str(expiration_ymd).strip())
        except ValueError:
            exp_date = None
        if exp_date is not None:
            status_fn = market_day_status_fn or _weekday_market_day_status
            candidate = exp_date + timedelta(days=1)
            day_status = None
            for _ in range(_MAX_CALENDAR_LOOKAHEAD_DAYS):
                current_status = str(status_fn(market, candidate) or "").strip().lower()
                if current_status != "closed":
                    day_status = current_status
                    break
                candidate += timedelta(days=1)
            if day_status is not None:
                session_type = "MORNING" if day_status == "half_day" else "WHOLE"
                deadline_dt = settlement_deadline_for_trading_day(
                    market=market,
                    trading_day_ymd=candidate.isoformat(),
                    session_type=session_type,
                )
                next_check_ms = int(deadline_dt.timestamp() * 1000)
                source = "scheduled_market_calendar"

    if next_check_ms is None and pending_ms is not None:
        next_check_ms = pending_ms
        source = "lifecycle_pending_until"

    next_check_at_utc: str | None = None
    next_check_at_local: str | None = None
    if next_check_ms is not None:
        dt_utc = datetime.fromtimestamp(next_check_ms / 1000.0, tz=timezone.utc)
        next_check_at_utc = dt_utc.isoformat()
        if tz_name:
            next_check_at_local = dt_utc.astimezone(ZoneInfo(tz_name)).isoformat()

    now_dt = _coerce_utc(now_utc)
    now_ms = int(now_dt.timestamp() * 1000) if now_dt is not None else None
    state_norm = str(lifecycle_state or "").strip().lower()
    deadline_elapsed = (state_norm == "needs_review") or (
        next_check_ms is not None and now_ms is not None and now_ms >= next_check_ms
    )
    return {
        "next_check_ms": next_check_ms,
        "next_check_at_utc": next_check_at_utc,
        "next_check_at_local": next_check_at_local,
        "origin_market_timezone": tz_name,
        "next_check_source": source,
        "deadline_elapsed": deadline_elapsed,
    }


def build_pending_cash_reservations(
    raw_lot_items: Iterable[Mapping[str, Any]],
    *,
    now_utc: datetime | None = None,
    market_day_status_fn: MarketDayStatusFn | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Aggregate pending short-put collateral reservations by (account, symbol, currency, market).

    Duplicate lot_ids with identical facts are deduplicated idempotently;
    conflicting duplicate lot_ids are isolated into conflicts_by_ccy (never raise).
    """
    seen_lots: dict[str, tuple[Any, ...]] = {}
    conflicts_by_ccy: dict[str, list[str]] = {}
    grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    for raw in raw_lot_items:
        if not isinstance(raw, Mapping):
            continue
        lot_id = str(raw.get("lot_id") or "").strip()
        account = str(raw.get("account") or "").strip().lower()
        symbol = normalize_symbol(raw.get("symbol"))
        currency = _norm_currency(raw.get("currency"))
        origin_market = str(raw.get("origin_market") or symbol_market(symbol) or "UNKNOWN").strip().upper() or "UNKNOWN"
        reserved_cap = _finite_float(raw.get("reserved_cap"))
        pending_contracts = _positive_int(raw.get("pending_contracts")) or 0
        expiration_ymd = str(raw.get("expiration_ymd") or "").strip()

        if not symbol or not currency or reserved_cap is None or reserved_cap < 0:
            conflicts_by_ccy.setdefault(currency or "UNKNOWN", []).append(symbol or lot_id or "UNKNOWN")
            continue
        if reserved_cap == 0.0:
            continue

        signature = (
            account,
            symbol,
            currency,
            origin_market,
            pending_contracts,
            round(reserved_cap, 6),
            expiration_ymd,
        )
        if lot_id:
            prior = seen_lots.get(lot_id)
            if prior is not None:
                if prior == signature:
                    continue
                prior_symbol = str(prior[1] or "") or lot_id
                prior_currency = str(prior[2] or "") or "UNKNOWN"
                conflicts_by_ccy.setdefault(prior_currency, []).append(prior_symbol)
                conflicts_by_ccy.setdefault(currency or "UNKNOWN", []).append(symbol)
                continue
            seen_lots[lot_id] = signature

        lifecycle_state = str(raw.get("lifecycle_state") or "").strip().lower()
        raw_reasons = raw.get("reason_codes") or ()
        reason_codes = [str(code).strip() for code in raw_reasons if str(code or "").strip()]
        timing = resolve_pending_next_check_time(
            origin_market=origin_market,
            expiration_ymd=expiration_ymd or None,
            timing_policy_hash=str(raw.get("timing_policy_hash") or "").strip() or None,
            pending_until_ms=_positive_int(raw.get("pending_until_ms")),
            lifecycle_state=lifecycle_state or None,
            now_utc=now_utc,
            market_day_status_fn=market_day_status_fn,
        )

        key = (account, symbol, currency, origin_market)
        bucket = grouped.get(key)
        if bucket is None:
            bucket = {
                "account": account,
                "symbol": symbol,
                "currency": currency,
                "origin_market": origin_market,
                "reserved_cap": 0.0,
                "pending_contracts": 0,
                "expiration_ymds": set(),
                "lifecycle_states": set(),
                "reason_codes": set(),
                "next_check_ms": None,
                "next_check_at_utc": None,
                "next_check_at_local": None,
                "origin_market_timezone": timing["origin_market_timezone"],
                "next_check_source": "unavailable",
                "deadline_elapsed": False,
            }
            grouped[key] = bucket

        bucket["reserved_cap"] += reserved_cap
        bucket["pending_contracts"] += pending_contracts
        if expiration_ymd:
            bucket["expiration_ymds"].add(expiration_ymd)
        if lifecycle_state:
            bucket["lifecycle_states"].add(lifecycle_state)
        bucket["reason_codes"].update(reason_codes)
        bucket["deadline_elapsed"] = bool(bucket["deadline_elapsed"] or timing["deadline_elapsed"])

        candidate_ms = timing["next_check_ms"]
        if candidate_ms is not None and (
            bucket["next_check_ms"] is None or candidate_ms > bucket["next_check_ms"]
        ):
            bucket["next_check_ms"] = candidate_ms
            bucket["next_check_at_utc"] = timing["next_check_at_utc"]
            bucket["next_check_at_local"] = timing["next_check_at_local"]
            bucket["origin_market_timezone"] = timing["origin_market_timezone"]
            bucket["next_check_source"] = timing["next_check_source"]

    normalized_conflicts = {
        ccy: sorted(set(symbols)) for ccy, symbols in conflicts_by_ccy.items()
    }
    conflicted_pairs = {
        (ccy, sym)
        for ccy, symbols in normalized_conflicts.items()
        for sym in symbols
    }

    out: list[dict[str, Any]] = []
    for key in sorted(grouped, key=lambda item: (item[0], item[3], item[2], item[1])):
        bucket = grouped[key]
        if (bucket["currency"], bucket["symbol"]) in conflicted_pairs:
            continue
        codes = sorted(bucket["reason_codes"])
        out.append(
            {
                "account": bucket["account"],
                "symbol": bucket["symbol"],
                "currency": bucket["currency"],
                "origin_market": bucket["origin_market"],
                "reserved_cap": round(float(bucket["reserved_cap"]), 6),
                "pending_contracts": int(bucket["pending_contracts"]),
                "expiration_ymds": sorted(bucket["expiration_ymds"]),
                "lifecycle_states": sorted(bucket["lifecycle_states"]),
                "reason": _select_primary_reason(codes),
                "reason_codes": codes,
                "next_check_at_utc": bucket["next_check_at_utc"],
                "next_check_at_local": bucket["next_check_at_local"],
                "origin_market_timezone": bucket["origin_market_timezone"],
                "next_check_source": bucket["next_check_source"],
                "deadline_elapsed": bool(bucket["deadline_elapsed"]),
            }
        )

    return out, normalized_conflicts


def classify_cash_secured_availability(
    option_ctx: Mapping[str, Any] | None,
    *,
    portfolio_ctx: Mapping[str, Any] | None = None,
    ledger_error: str | None = None,
    extra_conflicts_by_ccy: Mapping[str, Iterable[str]] | None = None,
) -> CashSecuredAvailability:
    """Classify option collateral availability into available, partial (single-ccy isolated), or unavailable."""
    if ledger_error:
        return CashSecuredAvailability(
            scope_status="unavailable",
            global_reason=str(ledger_error),
            blocked_currencies=(),
            unavailable_by_symbol={},
            unavailable_by_ccy={},
            blocked_symbols_by_ccy={},
        )
    if not isinstance(option_ctx, Mapping):
        return CashSecuredAvailability(
            scope_status="unavailable",
            global_reason="option_positions_cash_secured_context_unavailable",
            blocked_currencies=(),
            unavailable_by_symbol={},
            unavailable_by_ccy={},
            blocked_symbols_by_ccy={},
        )
    context_status = str(option_ctx.get("context_status") or "").strip().lower()
    if context_status and context_status != "available":
        return CashSecuredAvailability(
            scope_status="unavailable",
            global_reason="option_positions_cash_secured_context_unavailable",
            blocked_currencies=(),
            unavailable_by_symbol={},
            unavailable_by_ccy={},
            blocked_symbols_by_ccy={},
        )
    ledger = option_ctx.get("ledger")
    if isinstance(ledger, Mapping) and bool(ledger.get("fail_closed")):
        return CashSecuredAvailability(
            scope_status="unavailable",
            global_reason="option_position_ledger_unavailable",
            blocked_currencies=(),
            unavailable_by_symbol={},
            unavailable_by_ccy={},
            blocked_symbols_by_ccy={},
        )

    unavailable = cash_secured_unavailable_for_cash_snapshot(
        dict(option_ctx),
        dict(portfolio_ctx) if isinstance(portfolio_ctx, Mapping) else None,
    )
    if isinstance(unavailable, str):
        return CashSecuredAvailability(
            scope_status="unavailable",
            global_reason=unavailable,
            blocked_currencies=(),
            unavailable_by_symbol={},
            unavailable_by_ccy={},
            blocked_symbols_by_ccy={},
        )
    if unavailable is not None and not isinstance(unavailable, Mapping):
        return CashSecuredAvailability(
            scope_status="unavailable",
            global_reason="option_cash_secured_context_invalid",
            blocked_currencies=(),
            unavailable_by_symbol={},
            unavailable_by_ccy={},
            blocked_symbols_by_ccy={},
        )

    norm_unavail_by_sym: dict[str, str] = {}
    if isinstance(unavailable, Mapping):
        for sym, reason in unavailable.items():
            sym_clean = normalize_symbol(sym)
            if not sym_clean:
                return CashSecuredAvailability(
                    scope_status="unavailable",
                    global_reason="option_cash_secured_context_invalid",
                    blocked_currencies=(),
                    unavailable_by_symbol={},
                    unavailable_by_ccy={},
                    blocked_symbols_by_ccy={},
                )
            norm_unavail_by_sym[sym_clean] = (
                str(reason or "cash_secured_basis_missing").strip() or "cash_secured_basis_missing"
            )

    raw_by_ccy = option_ctx.get("cash_secured_unavailable_by_ccy")
    combined_conflicts = dict(extra_conflicts_by_ccy or {})
    if isinstance(option_ctx.get("cash_secured_pending_conflicts_by_ccy"), Mapping):
        for ccy, syms in option_ctx["cash_secured_pending_conflicts_by_ccy"].items():
            if isinstance(syms, Iterable) and not isinstance(syms, (str, bytes)):
                combined_conflicts.setdefault(str(ccy), []).extend(str(s) for s in syms)

    if combined_conflicts:
        for ccy, syms in combined_conflicts.items():
            for sym in syms:
                sym_clean = normalize_symbol(sym) or str(sym)
                norm_unavail_by_sym.setdefault(sym_clean, "duplicate_pending_lot_conflict")

    if not norm_unavail_by_sym:
        return CashSecuredAvailability(
            scope_status="available",
            global_reason=None,
            blocked_currencies=(),
            unavailable_by_symbol={},
            unavailable_by_ccy={},
            blocked_symbols_by_ccy={},
        )

    # Validate strict single-currency scoping: every unavailable symbol must map to
    # a known supported currency in {"CNY", "HKD", "USD"} (never UNKNOWN).
    merged_by_ccy: dict[str, list[str]] = {}
    valid_by_ccy = True
    if isinstance(raw_by_ccy, Mapping):
        for raw_ccy, raw_syms in raw_by_ccy.items():
            ccy = _norm_currency(raw_ccy)
            if ccy not in SUPPORTED_OCCUPANCY_CURRENCIES or not isinstance(raw_syms, list):
                valid_by_ccy = False
                break
            merged_by_ccy.setdefault(ccy, []).extend(
                normalize_symbol(s) for s in raw_syms if normalize_symbol(s)
            )
    elif raw_by_ccy is not None:
        valid_by_ccy = False
    elif not combined_conflicts:
        valid_by_ccy = False

    if valid_by_ccy and combined_conflicts:
        for raw_ccy, raw_syms in combined_conflicts.items():
            ccy = _norm_currency(raw_ccy)
            if ccy not in SUPPORTED_OCCUPANCY_CURRENCIES:
                valid_by_ccy = False
                break
            merged_by_ccy.setdefault(ccy, []).extend(
                normalize_symbol(s) for s in raw_syms if normalize_symbol(s)
            )

    mapped_symbols: set[str] = set()
    blocked_symbols_by_ccy: dict[str, dict[str, str]] = {}
    cleaned_by_ccy: dict[str, list[str]] = {}
    if valid_by_ccy:
        for ccy, syms in sorted(merged_by_ccy.items()):
            unique_syms = sorted(set(syms))
            if not unique_syms:
                continue
            cleaned_by_ccy[ccy] = unique_syms
            mapped_symbols.update(unique_syms)
            blocked_symbols_by_ccy[ccy] = {
                sym: norm_unavail_by_sym.get(sym, "cash_secured_basis_missing")
                for sym in unique_syms
                if sym in norm_unavail_by_sym
            }
        # Every unavailable symbol must be mapped to a known supported currency.
        if not (set(norm_unavail_by_sym) <= mapped_symbols):
            valid_by_ccy = False

    if not valid_by_ccy:
        summary = ";".join(
            f"{sym}:{reason}" for sym, reason in sorted(norm_unavail_by_sym.items())
        )
        raw_ccy_out: dict[str, list[str]] = {}
        if isinstance(raw_by_ccy, Mapping):
            for k, v in raw_by_ccy.items():
                if isinstance(v, list):
                    raw_ccy_out[str(k)] = [str(item) for item in v]
        return CashSecuredAvailability(
            scope_status="unavailable",
            global_reason=summary,
            blocked_currencies=(),
            unavailable_by_symbol=norm_unavail_by_sym,
            unavailable_by_ccy=raw_ccy_out,
            blocked_symbols_by_ccy={},
        )

    blocked = tuple(
        sorted(ccy for ccy, sym_map in blocked_symbols_by_ccy.items() if sym_map)
    )
    if not blocked:
        summary = ";".join(
            f"{sym}:{reason}" for sym, reason in sorted(norm_unavail_by_sym.items())
        )
        return CashSecuredAvailability(
            scope_status="unavailable",
            global_reason=summary,
            blocked_currencies=(),
            unavailable_by_symbol=norm_unavail_by_sym,
            unavailable_by_ccy=cleaned_by_ccy,
            blocked_symbols_by_ccy={},
        )
    return CashSecuredAvailability(
        scope_status="partial",
        global_reason=None,
        blocked_currencies=blocked,
        unavailable_by_symbol=norm_unavail_by_sym,
        unavailable_by_ccy=cleaned_by_ccy,
        blocked_symbols_by_ccy={ccy: blocked_symbols_by_ccy[ccy] for ccy in blocked},
    )


def _normalize_cash_balance_strict(
    cash_by_currency: Mapping[str, Any] | None,
) -> tuple[dict[str, float] | None, bool]:
    if cash_by_currency is None:
        return {}, True
    if not isinstance(cash_by_currency, Mapping):
        return None, False
    out: dict[str, float] = {}
    for raw_ccy, raw_amount in cash_by_currency.items():
        ccy = _norm_currency(raw_ccy)
        if not ccy:
            return None, False
        amount = _finite_float(raw_amount)
        if amount is None:
            return None, False
        out[ccy] = out.get(ccy, 0.0) + amount
    return out, True


def _normalize_secured_total_strict(
    option_ctx: Mapping[str, Any],
) -> tuple[dict[str, float], set[str], bool]:
    invalid_ccys: set[str] = set()
    raw_total = option_ctx.get("cash_secured_total_by_ccy")
    if raw_total is not None and not isinstance(raw_total, Mapping):
        return {}, invalid_ccys, True
    raw_by_sym = option_ctx.get("cash_secured_by_symbol_by_ccy")
    if raw_by_sym is not None and not isinstance(raw_by_sym, Mapping):
        return {}, invalid_ccys, True
    if isinstance(raw_total, Mapping) and raw_total:
        out: dict[str, float] = {}
        for raw_ccy, raw_amount in raw_total.items():
            ccy = _norm_currency(raw_ccy)
            if not ccy:
                return {}, invalid_ccys, True
            amount = _finite_float(raw_amount)
            if amount is None or amount < -_EPS:
                invalid_ccys.add(ccy)
                continue
            out[ccy] = out.get(ccy, 0.0) + max(0.0, amount)
        return out, invalid_ccys, False
    if isinstance(raw_by_sym, Mapping):
        for amounts in raw_by_sym.values():
            if not isinstance(amounts, Mapping):
                return {}, invalid_ccys, True
            for raw_ccy in amounts:
                if not _norm_currency(raw_ccy):
                    return {}, invalid_ccys, True
    by_sym = normalize_cash_secured_by_symbol_by_ccy(dict(option_ctx))
    return normalize_cash_secured_total_by_ccy(dict(option_ctx), by_symbol_by_ccy=by_sym), invalid_ccys, False


def _normalize_pending_by_symbol_by_ccy(
    option_ctx: Mapping[str, Any],
) -> tuple[dict[str, dict[str, float]], dict[str, float], set[str], bool]:
    raw = option_ctx.get("cash_secured_pending_by_symbol_by_ccy")
    by_sym: dict[str, dict[str, float]] = {}
    by_ccy: dict[str, float] = {}
    invalid_ccys: set[str] = set()
    if raw is None:
        return by_sym, by_ccy, invalid_ccys, False
    if not isinstance(raw, Mapping):
        return by_sym, by_ccy, invalid_ccys, True
    for raw_sym, amounts in raw.items():
        sym = normalize_symbol(raw_sym)
        if not isinstance(amounts, Mapping):
            return {}, {}, invalid_ccys, True
        if not sym:
            return {}, {}, invalid_ccys, True
        for raw_ccy, raw_amt in amounts.items():
            ccy = _norm_currency(raw_ccy)
            if not ccy:
                return {}, {}, invalid_ccys, True
            amt = _finite_float(raw_amt)
            if amt is None or amt < -_EPS:
                invalid_ccys.add(ccy)
                continue
            if amt <= 0.0:
                continue
            by_sym.setdefault(sym, {})[ccy] = by_sym.get(sym, {}).get(ccy, 0.0) + amt
            by_ccy[ccy] = by_ccy.get(ccy, 0.0) + amt
    return by_sym, by_ccy, invalid_ccys, False


def _normalize_or_synthesize_pending_reservations(
    *,
    option_ctx: Mapping[str, Any],
    account: str | None,
    pending_by_symbol_by_ccy: Mapping[str, Mapping[str, float]],
    blocked_currencies: set[str],
    now_utc: datetime | None,
    market_day_status_fn: MarketDayStatusFn | None,
) -> list[dict[str, Any]]:
    raw_items = option_ctx.get("cash_secured_pending_reservations")
    account_fallback = str(
        account
        or (
            (option_ctx.get("filters") or {}).get("account")
            if isinstance(option_ctx.get("filters"), Mapping)
            else ""
        )
        or ""
    ).strip().lower()

    if isinstance(raw_items, list) and raw_items:
        out: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            ccy = _norm_currency(item.get("currency"))
            if not ccy or ccy in blocked_currencies:
                continue
            cap = _finite_float(item.get("reserved_cap"))
            if cap is None or cap <= 0:
                continue
            sym = normalize_symbol(item.get("symbol"))
            origin = str(item.get("origin_market") or symbol_market(sym) or "UNKNOWN").strip().upper() or "UNKNOWN"
            next_utc = item.get("next_check_at_utc")
            next_local = item.get("next_check_at_local")
            tz_name = item.get("origin_market_timezone") or MARKET_TIMEZONES.get(origin)
            next_source = str(item.get("next_check_source") or "unavailable")
            deadline_elapsed = bool(item.get("deadline_elapsed", False))
            exp_ymds = [str(e).strip() for e in (item.get("expiration_ymds") or []) if str(e or "").strip()]
            if next_utc is None and exp_ymds and origin in {"US", "HK"}:
                resolved = resolve_pending_next_check_time(
                    origin_market=origin,
                    expiration_ymd=max(exp_ymds),
                    lifecycle_state=(item.get("lifecycle_states") or [None])[0],
                    now_utc=now_utc,
                    market_day_status_fn=market_day_status_fn,
                )
                next_utc = resolved["next_check_at_utc"]
                next_local = resolved["next_check_at_local"]
                tz_name = resolved["origin_market_timezone"]
                next_source = resolved["next_check_source"]
                deadline_elapsed = bool(deadline_elapsed or resolved["deadline_elapsed"])
            now_dt = _coerce_utc(now_utc)
            if (
                not deadline_elapsed
                and isinstance(next_utc, str)
                and next_utc.strip()
                and now_dt is not None
            ):
                try:
                    parsed_next = datetime.fromisoformat(next_utc.strip())
                    parsed_next = (
                        parsed_next.replace(tzinfo=timezone.utc)
                        if parsed_next.tzinfo is None
                        else parsed_next.astimezone(timezone.utc)
                    )
                    if now_dt >= parsed_next:
                        deadline_elapsed = True
                except ValueError:
                    pass
            out.append(
                {
                    "account": str(item.get("account") or account_fallback).strip().lower(),
                    "symbol": sym,
                    "currency": ccy,
                    "origin_market": origin,
                    "reserved_cap": round(cap, 6),
                    "pending_contracts": _positive_int(item.get("pending_contracts")) or 0,
                    "expiration_ymds": sorted(set(exp_ymds)),
                    "lifecycle_states": sorted(
                        {str(s).strip().lower() for s in (item.get("lifecycle_states") or []) if str(s or "").strip()}
                    ),
                    "reason": str(item.get("reason") or "option_close_settlement_pending").strip()
                    or "option_close_settlement_pending",
                    "reason_codes": sorted(
                        {str(c).strip() for c in (item.get("reason_codes") or []) if str(c or "").strip()}
                    ),
                    "next_check_at_utc": str(next_utc) if next_utc else None,
                    "next_check_at_local": str(next_local) if next_local else None,
                    "origin_market_timezone": str(tz_name) if tz_name else None,
                    "next_check_source": next_source,
                    "deadline_elapsed": deadline_elapsed,
                }
            )
        out.sort(key=lambda r: (r["account"], r["origin_market"], r["currency"], r["symbol"]))
        return out

    # Backward-compatible synthesis from cash_secured_pending_by_symbol_by_ccy.
    synthesized: list[dict[str, Any]] = []
    for sym, ccy_map in sorted(pending_by_symbol_by_ccy.items()):
        origin = str(symbol_market(sym) or "UNKNOWN").strip().upper() or "UNKNOWN"
        tz_name = MARKET_TIMEZONES.get(origin)
        for ccy, amt in sorted(ccy_map.items()):
            if ccy in blocked_currencies or amt <= 0:
                continue
            synthesized.append(
                {
                    "account": account_fallback,
                    "symbol": sym,
                    "currency": ccy,
                    "origin_market": origin,
                    "reserved_cap": round(float(amt), 6),
                    "pending_contracts": 0,
                    "expiration_ymds": [],
                    "lifecycle_states": [],
                    "reason": "option_close_settlement_pending",
                    "reason_codes": [],
                    "next_check_at_utc": None,
                    "next_check_at_local": None,
                    "origin_market_timezone": tz_name,
                    "next_check_source": "unavailable",
                    "deadline_elapsed": False,
                }
            )
    synthesized.sort(key=lambda r: (r["account"], r["origin_market"], r["currency"], r["symbol"]))
    return synthesized


def project_cash_occupancy(
    *,
    account: str | None,
    cash_by_currency: Mapping[str, Any] | None,
    option_ctx: Mapping[str, Any] | None,
    cash_usable: bool,
    withdrawal_usable: bool = True,
    assigned_by_currency: Mapping[str, Any] | None = None,
    assigned_blocked_currencies: Iterable[str] = (),
    assigned_usable: bool = True,
    assigned_unavailable_reason: str | None = None,
    ledger_error: str | None = None,
    now_utc: datetime | None = None,
    market_day_status_fn: MarketDayStatusFn | None = None,
) -> CashOccupancyProjection:
    """Single source of truth projecting confirmed, pending cap, assigned reserve, and conservative available per currency."""
    account_norm = str(account or "").strip().lower() or None
    availability = classify_cash_secured_availability(
        option_ctx,
        ledger_error=ledger_error,
    )

    effective_cash_usable = bool(cash_usable and withdrawal_usable and assigned_usable)
    cash_norm, cash_valid = (
        _normalize_cash_balance_strict(cash_by_currency)
        if effective_cash_usable
        else ({}, True)
    )
    assigned_norm, assigned_valid = _normalize_cash_balance_strict(assigned_by_currency)
    if assigned_valid and assigned_norm and any(v < -_EPS for v in assigned_norm.values()):
        assigned_valid = False
    assigned_blocked: set[str] = set()
    for raw_ccy in assigned_blocked_currencies or ():
        ccy_code = _norm_currency(raw_ccy)
        if ccy_code not in SUPPORTED_OCCUPANCY_CURRENCIES:
            assigned_valid = False
            break
        assigned_blocked.add(ccy_code)

    if effective_cash_usable and not cash_valid:
        return CashOccupancyProjection(
            schema_version=CASH_OCCUPANCY_SCHEMA_VERSION,
            account=account_norm,
            scope_status="unavailable",
            global_unavailable_reason="cash_by_currency_invalid",
            blocked_currencies=(),
            available_currencies=(),
            by_currency={},
            pending_reservations=[],
            confirmed_by_currency={},
            pending_reserved_cap_by_currency={},
            conservative_available_by_currency={},
            unavailable_by_symbol=availability.unavailable_by_symbol,
            unavailable_by_ccy=availability.unavailable_by_ccy,
            assigned_reserved_by_currency={},
        )

    if not assigned_valid:
        return CashOccupancyProjection(
            schema_version=CASH_OCCUPANCY_SCHEMA_VERSION,
            account=account_norm,
            scope_status="unavailable",
            global_unavailable_reason=assigned_unavailable_reason or "assignment_cash_reserve_invalid",
            blocked_currencies=(),
            available_currencies=(),
            by_currency={},
            pending_reservations=[],
            confirmed_by_currency={},
            pending_reserved_cap_by_currency={},
            conservative_available_by_currency={},
            unavailable_by_symbol=availability.unavailable_by_symbol,
            unavailable_by_ccy=availability.unavailable_by_ccy,
            assigned_reserved_by_currency={},
        )

    cash_map = cash_norm or {}
    assigned_map = {ccy: max(0.0, amt) for ccy, amt in (assigned_norm or {}).items() if amt > 0.0}
    if availability.scope_status == "unavailable":
        all_ccys = sorted(set(cash_map) | set(availability.unavailable_by_ccy) | set(assigned_map) | assigned_blocked)
        global_reason = availability.global_reason or "option_cash_secured_unavailable"
        by_currency = {
            ccy: {
                "currency": ccy,
                "status": "unavailable",
                "cash_available": round(cash_map[ccy], 6) if effective_cash_usable and ccy in cash_map else None,
                "confirmed": None,
                "pending_reserved_cap": None,
                "assigned_reserved": None,
                "total_secured": None,
                "conservative_available": None,
                "unavailable_reason": global_reason,
                "unavailable_symbols": dict(availability.unavailable_by_symbol),
            }
            for ccy in all_ccys
        }
        return CashOccupancyProjection(
            schema_version=CASH_OCCUPANCY_SCHEMA_VERSION,
            account=account_norm,
            scope_status="unavailable",
            global_unavailable_reason=global_reason,
            blocked_currencies=tuple(all_ccys),
            available_currencies=(),
            by_currency=by_currency,
            pending_reservations=[],
            confirmed_by_currency={},
            pending_reserved_cap_by_currency={},
            conservative_available_by_currency={},
            unavailable_by_symbol=availability.unavailable_by_symbol,
            unavailable_by_ccy=availability.unavailable_by_ccy,
            assigned_reserved_by_currency={},
        )

    opt = option_ctx if isinstance(option_ctx, Mapping) else {}
    total_secured_norm, invalid_secured_ccys, secured_global_invalid = _normalize_secured_total_strict(opt)
    pending_by_sym, pending_by_ccy, invalid_pending_ccys, pending_global_invalid = (
        _normalize_pending_by_symbol_by_ccy(opt)
    )
    if secured_global_invalid or pending_global_invalid:
        all_ccys = sorted(set(cash_map) | set(availability.unavailable_by_ccy) | set(assigned_map) | assigned_blocked)
        global_reason = "option_positions_cash_secured_context_unavailable"
        by_currency = {
            ccy: {
                "currency": ccy,
                "status": "unavailable",
                "cash_available": round(cash_map[ccy], 6) if effective_cash_usable and ccy in cash_map else None,
                "confirmed": None,
                "pending_reserved_cap": None,
                "assigned_reserved": None,
                "total_secured": None,
                "conservative_available": None,
                "unavailable_reason": global_reason,
                "unavailable_symbols": dict(availability.unavailable_by_symbol),
            }
            for ccy in all_ccys
        }
        return CashOccupancyProjection(
            schema_version=CASH_OCCUPANCY_SCHEMA_VERSION,
            account=account_norm,
            scope_status="unavailable",
            global_unavailable_reason=global_reason,
            blocked_currencies=tuple(all_ccys),
            available_currencies=(),
            by_currency=by_currency,
            pending_reservations=[],
            confirmed_by_currency={},
            pending_reserved_cap_by_currency={},
            conservative_available_by_currency={},
            unavailable_by_symbol=availability.unavailable_by_symbol,
            unavailable_by_ccy=availability.unavailable_by_ccy,
            assigned_reserved_by_currency={},
        )

    blocked_set = set(availability.blocked_currencies) | invalid_secured_ccys | invalid_pending_ccys | assigned_blocked
    all_currencies = sorted(
        set(cash_map) | set(total_secured_norm) | set(pending_by_ccy) | set(assigned_map) | blocked_set
    )

    by_currency: dict[str, dict[str, Any]] = {}
    confirmed_by_ccy: dict[str, float] = {}
    pending_cap_by_ccy: dict[str, float] = {}
    assigned_by_ccy: dict[str, float] = {}
    conservative_by_ccy: dict[str, float] = {}
    available_ccys: list[str] = []

    for ccy in all_currencies:
        has_cash = effective_cash_usable
        cash_avail = round(cash_map.get(ccy, 0.0), 6) if has_cash else None

        if ccy in blocked_set:
            sym_map = availability.blocked_symbols_by_ccy.get(ccy, {})
            if ccy in assigned_blocked and not sym_map:
                reason = assigned_unavailable_reason or "assignment_cash_reserve_conflict"
            else:
                reason = (
                    ";".join(f"{sym}:{r}" for sym, r in sorted(sym_map.items()))
                    if sym_map
                    else "cash_secured_amount_invalid"
                )
            by_currency[ccy] = {
                "currency": ccy,
                "status": "unavailable",
                "cash_available": cash_avail,
                "confirmed": None,
                "pending_reserved_cap": None,
                "assigned_reserved": None,
                "total_secured": None,
                "conservative_available": None,
                "unavailable_reason": reason,
                "unavailable_symbols": dict(sym_map),
            }
            continue

        total_raw = float(total_secured_norm.get(ccy, 0.0))
        pending_raw = float(pending_by_ccy.get(ccy, 0.0))
        assigned_raw = float(assigned_map.get(ccy, 0.0))
        if pending_raw > total_raw + _EPS:
            blocked_set.add(ccy)
            by_currency[ccy] = {
                "currency": ccy,
                "status": "unavailable",
                "cash_available": cash_avail,
                "confirmed": None,
                "pending_reserved_cap": None,
                "assigned_reserved": None,
                "total_secured": None,
                "conservative_available": None,
                "unavailable_reason": "cash_secured_pending_exceeds_total",
                "unavailable_symbols": {},
            }
            continue

        pending_cap = round(max(0.0, min(pending_raw, total_raw)), 6)
        confirmed = round(max(0.0, total_raw - pending_cap), 6)
        if not assigned_usable:
            assigned_res: float | None = None
            total_clean: float | None = None
            conservative: float | None = None
        else:
            assigned_res = round(max(0.0, assigned_raw), 6)
            total_clean = round(
                float(Decimal(str(confirmed)) + Decimal(str(pending_cap)) + Decimal(str(assigned_res))),
                6,
            )
            conservative = (
                round(float(Decimal(str(cash_avail)) - Decimal(str(total_clean))), 6)
                if cash_avail is not None
                else None
            )

        unavailable_reason = None
        if not has_cash:
            if not assigned_usable:
                unavailable_reason = assigned_unavailable_reason or "assignment_cash_reserve_unavailable"
            elif not withdrawal_usable:
                unavailable_reason = "withdrawal_reserve_unavailable"
            else:
                unavailable_reason = "portfolio_cash_unavailable"

        by_currency[ccy] = {
            "currency": ccy,
            "status": "available" if has_cash else "unavailable",
            "cash_available": cash_avail,
            "confirmed": confirmed,
            "pending_reserved_cap": pending_cap,
            "assigned_reserved": assigned_res,
            "total_secured": total_clean,
            "conservative_available": conservative,
            "unavailable_reason": unavailable_reason,
            "unavailable_symbols": {},
        }
        confirmed_by_ccy[ccy] = confirmed
        pending_cap_by_ccy[ccy] = pending_cap
        if assigned_res is not None:
            assigned_by_ccy[ccy] = assigned_res
        if conservative is not None:
            conservative_by_ccy[ccy] = conservative
            available_ccys.append(ccy)

    pending_reservations = _normalize_or_synthesize_pending_reservations(
        option_ctx=opt,
        account=account_norm,
        pending_by_symbol_by_ccy=pending_by_sym,
        blocked_currencies=blocked_set,
        now_utc=now_utc,
        market_day_status_fn=market_day_status_fn,
    )

    if not effective_cash_usable:
        scope_status = "unavailable"
        if not assigned_usable:
            global_reason = assigned_unavailable_reason or "assignment_cash_reserve_unavailable"
        elif not withdrawal_usable:
            global_reason = "withdrawal_reserve_unavailable"
        else:
            global_reason = "portfolio_cash_unavailable"
    elif blocked_set:
        scope_status = "partial" if available_ccys else "unavailable"
        global_reason = None if available_ccys else (
            assigned_unavailable_reason
            if assigned_blocked and not availability.blocked_currencies
            else "option_cash_secured_unavailable"
        )
    else:
        scope_status = "available"
        global_reason = None

    return CashOccupancyProjection(
        schema_version=CASH_OCCUPANCY_SCHEMA_VERSION,
        account=account_norm,
        scope_status=scope_status,
        global_unavailable_reason=global_reason,
        blocked_currencies=tuple(sorted(blocked_set)),
        available_currencies=tuple(sorted(available_ccys)),
        by_currency=by_currency,
        pending_reservations=pending_reservations,
        confirmed_by_currency=confirmed_by_ccy,
        pending_reserved_cap_by_currency=pending_cap_by_ccy,
        conservative_available_by_currency=conservative_by_ccy,
        unavailable_by_symbol=availability.unavailable_by_symbol,
        unavailable_by_ccy=availability.unavailable_by_ccy,
        assigned_reserved_by_currency=assigned_by_ccy,
    )


__all__ = [
    "CASH_OCCUPANCY_SCHEMA_VERSION",
    "CashOccupancyProjection",
    "CashSecuredAvailability",
    "MarketDayStatusFn",
    "SUPPORTED_OCCUPANCY_CURRENCIES",
    "build_pending_cash_reservations",
    "classify_cash_secured_availability",
    "project_cash_occupancy",
    "resolve_pending_next_check_time",
]
