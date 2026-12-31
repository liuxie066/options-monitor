"""Pure projection for open-short-options assignment scenarios."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext
from functools import cached_property, lru_cache
from typing import Any, Iterable, Mapping, Sequence

from domain.domain.trade_contract_identity import contract_share_quantity
from domain.domain.fee_calc import (
    FUTU_HK_FEE_SCHEDULE_URL,
    FUTU_US_FEE_SCHEDULE_URL,
    calc_futu_hk_terminal_fee,
    calc_futu_stock_fee,
)
from domain.domain.ledger.position_fields import normalize_broker
from domain.domain.option_position_identity import normalize_currency as _normalize_currency
from domain.domain.symbol_identity import SymbolIdentity, resolve_symbol_identity


from domain.domain.portfolio_query_enums import ASSIGNMENT_SCENARIOS

SCHEMA_VERSION = "portfolio.assignment_scenario.v1"
PORTFOLIO_EVIDENCE_VERSION = "portfolio.valuation_evidence.v1"
_SCENARIO_SCOPE = {
    "short_put": "all_open_short_put_assigned",
    "short_call": "all_open_short_call_assigned",
    "all_short": "all_open_short_put_and_call_assigned",
}
_MONEY = Decimal("0.01")
_NATIVE_MONEY = Decimal("0.000001")
_RATE = Decimal("0.000001")
_ZERO = Decimal("0")


@lru_cache(maxsize=4096)
def _scan_symbol_identity(text: str) -> SymbolIdentity | None:
    return resolve_symbol_identity(text)


def canonical_symbol(value: Any) -> str | None:
    identity = _scan_symbol_identity(str(value or "").strip())
    return identity.canonical if identity else None


@lru_cache(maxsize=4096)
def _scan_currency(text: str) -> str:
    return _normalize_currency(text)


def normalize_scan_currency(value: Any) -> str:
    return _scan_currency(str(value or "").strip().upper())



def _decimal(value: Any) -> Decimal | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


def _positive(value: Any) -> Decimal | None:
    result = _decimal(value)
    return result if result is not None and result > 0 else None


def _integer(value: Any) -> int | None:
    number = _positive(value)
    if number is None or number != number.to_integral_value():
        return None
    return int(number)


def _text(value: Any) -> str:
    return str(value or "").strip()


def validate_assignment_scenario(scenario: str) -> None:
    if scenario not in ASSIGNMENT_SCENARIOS:
        raise ValueError(f"scenario must be one of: {', '.join(ASSIGNMENT_SCENARIOS)}")


def select_assignment_positions(
    option_positions: Sequence[Mapping[str, Any]], *, accounts: Sequence[str],
    scenario: str = "all_short", symbol: str | None = None,
) -> list[Mapping[str, Any]]:
    """Select open shorts for both account scenarios and candidate sizing."""
    validate_assignment_scenario(scenario)
    selected_accounts = {_text(account).lower() for account in accounts}
    option_types = {"put", "call"} if scenario == "all_short" else {scenario.removeprefix("short_")}
    selected_symbol = canonical_symbol(symbol) if symbol is not None else None
    return [
        row for row in option_positions
        if isinstance(row, Mapping)
        and _text(row.get("account")).lower() in selected_accounts
        and _text(row.get("status")).lower() == "open"
        and _text(row.get("side")).lower() == "short"
        and _text(row.get("option_type")).lower() in option_types
        and (symbol is None or canonical_symbol(row.get("symbol")) == selected_symbol)
    ]


def _direct_broker_baselines(portfolio_evidence: Mapping[str, Any]) -> set[tuple[str, str]]:
    bindings = portfolio_evidence.get("direct_broker_bindings")
    if not isinstance(bindings, Mapping):
        return set()
    # Application seals these bindings only after validating the cash capacity and complete stock scope.
    return {
        (account, normalize_broker(binding["broker_id"])) for account, binding in bindings.items()
        if isinstance(binding, Mapping) and binding.get("broker_id") in {"futu", "longbridge"}
        and binding.get("logical_account") == account and binding.get("status") == "available"
        and binding.get("broker_account_id")
        and binding.get("trd_env") in ({"REAL", "SIMULATE"} if binding["broker_id"] == "futu" else {"REAL"})
        and binding.get("market") in {"us", "hk"}
    }


def _money(value: Decimal | int | float | None) -> str | None:
    resolved = _decimal(value)
    if resolved is None:
        return None
    return format(resolved.quantize(_MONEY, rounding=ROUND_HALF_UP), "f")


def _native_money(value: Decimal | int | float | None) -> str | None:
    resolved = _decimal(value)
    if resolved is None:
        return None
    return format(resolved.quantize(_NATIVE_MONEY, rounding=ROUND_HALF_UP), "f")


def _rate(value: Decimal | int | float | None) -> str | None:
    resolved = _decimal(value)
    if resolved is None:
        return None
    return format(resolved.quantize(_RATE, rounding=ROUND_HALF_UP), "f")


def _quantity(value: Decimal | None) -> str | None:
    if value is None:
        return None
    normalized = value.normalize()
    return format(normalized, "f")


def _dedupe_warnings(items: Iterable[Any]) -> list[str]:
    return list(dict.fromkeys(_text(item) for item in items if _text(item)))


def _asset_category(row: Mapping[str, Any]) -> str:
    raw = _text(row.get("asset_type") or row.get("type")).lower()
    normalized = _text(row.get("normalized_type")).lower()
    if raw in {"cash", "mmf"} or normalized == "cash":
        return "cash"
    if raw == "crypto":
        return "crypto"
    if raw == "bond":
        return "bond"
    if raw in {
        "fund",
        "exchange_fund",
        "otc_fund",
        "cn_fund",
        "us_fund",
        "hk_fund",
        "etf",
    } or normalized == "fund":
        return "fund"
    if raw in {"a_stock", "hk_stock", "us_stock", "stock"} or normalized == "stock":
        return "stock"
    return "other"


def _quote_map(rows: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    result: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        code = canonical_symbol(row.get("code") or row.get("symbol"))
        if code and code not in result:
            result[code] = row
    return result


def _quote_native_value(
    quote: Mapping[str, Any] | None,
    *,
    expected_currency: str | None = None,
) -> tuple[Decimal | None, str | None]:
    if not isinstance(quote, Mapping):
        return None, "quote_missing"
    currency = normalize_scan_currency(quote.get("currency"))
    if expected_currency and currency != normalize_scan_currency(expected_currency):
        return None, "quote_currency_mismatch"
    native_price = _positive(quote.get("price_native") if "price_native" in quote else quote.get("price"))
    if native_price is None:
        return None, "native_price_missing"
    return native_price, None


def _quote_values(
    quote: Mapping[str, Any] | None,
    *,
    expected_currency: str | None = None,
) -> tuple[Decimal | None, Decimal | None, Decimal | None, str | None]:
    if not isinstance(quote, Mapping):
        return None, None, None, "quote_missing"
    currency = normalize_scan_currency(quote.get("currency"))
    if expected_currency and currency != normalize_scan_currency(expected_currency):
        return None, None, None, "quote_currency_mismatch"
    native_price = _positive(quote.get("price_native") if "price_native" in quote else quote.get("price"))
    cny_price = _positive(quote.get("price_cny") if "price_cny" in quote else quote.get("cny_price"))
    if currency == "CNY":
        exchange_rate = Decimal("1")
    else:
        exchange_rate = _positive(
            quote.get("exchange_rate_to_cny")
            if "exchange_rate_to_cny" in quote
            else quote.get("exchange_rate")
        )
    if native_price is None:
        return None, None, exchange_rate, "native_price_missing"
    if cny_price is None:
        return native_price, None, exchange_rate, "cny_price_missing"
    if exchange_rate is None:
        return native_price, cny_price, None, "fx_evidence_missing"
    return native_price, cny_price, exchange_rate, None


def _fee_fact(
    option: Mapping[str, Any],
    *,
    shares: int,
    strike: Decimal,
    currency: str,
    exchange_rate: Decimal,
    option_type: str,
) -> tuple[dict[str, Any], Decimal | None, bool]:
    broker = normalize_broker(option.get("broker"))
    source = FUTU_HK_FEE_SCHEDULE_URL if currency == "HKD" else FUTU_US_FEE_SCHEDULE_URL
    base = {
        "basis": "assignment_at_strike",
        "calculator": (
            "domain.domain.fee_calc.calc_futu_hk_terminal_fee"
            if currency == "HKD"
            else "domain.domain.fee_calc.calc_futu_stock_fee"
        ),
        "currency": currency,
        "is_sell": option_type == "call",
        "shares": shares,
        "strike": _native_money(strike),
        "source": source if currency in {"USD", "HKD"} else None,
    }
    if broker != "富途":
        return (
            {
                **base,
                "status": "missing",
                "estimated_stock_fee_native": None,
                "fee_native": None,
                "fee_cny": None,
                "reason": "unsupported_broker_fee_schedule",
                "calculator": None,
                "source": None,
            },
            None,
            False,
        )
    if currency not in {"USD", "HKD"}:
        return (
            {
                **base,
                "status": "missing",
                "estimated_stock_fee_native": None,
                "fee_native": None,
                "fee_cny": None,
                "reason": "unsupported_stock_fee_currency",
            },
            None,
            False,
        )
    if currency == "USD":
        try:
            estimated_native = Decimal(
                str(
                    calc_futu_stock_fee(
                        currency,
                        float(strike),
                        shares=shares,
                        is_sell=option_type == "call",
                    )
                )
            )
        except (TypeError, ValueError, ArithmeticError):
            return (
                {
                    **base,
                    "status": "missing",
                    "estimated_stock_fee_native": None,
                    "fee_native": None,
                    "fee_cny": None,
                    "reason": "stock_fee_estimate_failed",
                },
                None,
                False,
            )
        estimated_cny = estimated_native * exchange_rate
        return (
            {
                **base,
                "status": "missing",
                "estimated_stock_fee_native": _native_money(estimated_native),
                "estimated_stock_fee_cny": _money(estimated_cny),
                "fee_native": None,
                "fee_cny": None,
                "reason": "us_assignment_fee_rule_not_explicit",
            },
            None,
            False,
        )
    terminal = calc_futu_hk_terminal_fee(
        "assignment",
        order_price=float(strike),
        shares=shares,
        contracts=_integer(option.get("contracts_open")) or 0,
    )
    estimated_amount = terminal.get("estimated_amount")
    estimated_native = Decimal(str(estimated_amount)) if estimated_amount is not None else None
    estimated_cny = estimated_native * exchange_rate if estimated_native is not None else None
    return (
        {
            **base,
            "status": "missing",
            "estimated_stock_fee_native": _native_money(estimated_native),
            "estimated_stock_fee_cny": _money(estimated_cny),
            "fee_native": None,
            "fee_cny": None,
            "reason": terminal["reason"],
            "schedule_version": terminal["schedule_version"],
            "fee_plan_ref": terminal["fee_plan_ref"],
            "estimated_basis": terminal["estimated_basis"],
        },
        None,
        False,
    )


def _status_from(*, unavailable: bool, partial: bool) -> str:
    if unavailable:
        return "unavailable"
    return "partial" if partial else "complete"


def _portfolio_evidence_quality(
    *,
    accounts: Sequence[str],
    portfolio_evidence: Mapping[str, Any],
) -> tuple[bool, bool, list[str], dict[str, Any]]:
    warnings = [
        str(item)
        for item in (portfolio_evidence.get("warnings") or [])
        if str(item).strip()
    ]
    evidence_status = _text(portfolio_evidence.get("status")).lower()
    freshness = (
        dict(portfolio_evidence.get("freshness"))
        if isinstance(portfolio_evidence.get("freshness"), Mapping)
        else {}
    )
    freshness_status = _text(freshness.get("status")).lower()
    trust_status = _text(freshness.get("trust_status")).lower()
    unavailable = False
    partial = False

    if portfolio_evidence.get("success") is not True:
        unavailable = True
        warnings.append("portfolio evidence success is unconfirmed")
    if _text(portfolio_evidence.get("schema_version")) != PORTFOLIO_EVIDENCE_VERSION:
        unavailable = True
        warnings.append("portfolio evidence schema is missing or incompatible")
    if evidence_status == "unavailable":
        unavailable = True
    elif evidence_status == "partial":
        partial = True
    elif evidence_status != "complete":
        unavailable = True
        warnings.append("portfolio evidence status is missing or unsupported")

    if freshness_status in {"unavailable", "unknown", ""}:
        unavailable = True
        warnings.append("portfolio evidence freshness is unavailable")
    elif freshness_status == "stale":
        partial = True
        warnings.append("portfolio evidence is stale")
    elif freshness_status != "fresh":
        unavailable = True
        warnings.append("portfolio evidence freshness status is unsupported")

    if trust_status in {"unavailable", "untrusted", ""}:
        unavailable = True
        warnings.append("portfolio evidence is not trusted")
    elif trust_status == "partial":
        partial = True
        warnings.append("portfolio evidence trust is partial")
    elif trust_status != "trusted":
        unavailable = True
        warnings.append("portfolio evidence trust status is unsupported")

    normalized_accounts = [
        _text(item).lower()
        for item in accounts
        if _text(item)
    ]
    scope = (
        portfolio_evidence.get("scope")
        if isinstance(portfolio_evidence.get("scope"), Mapping)
        else {}
    )
    scope_accounts = [
        _text(item).lower()
        for item in (scope.get("accounts") or [])
        if _text(item)
    ]
    if scope_accounts != normalized_accounts:
        unavailable = True
        warnings.append("portfolio evidence account scope mismatch")

    source_snapshot = (
        portfolio_evidence.get("snapshot")
        if isinstance(portfolio_evidence.get("snapshot"), Mapping)
        else {}
    )
    if not _text(source_snapshot.get("snapshot_id")) or not _text(
        source_snapshot.get("observed_at")
        or source_snapshot.get("observed_at_utc")
    ):
        unavailable = True
        warnings.append("portfolio evidence snapshot identity is incomplete")

    rejected_quotes = portfolio_evidence.get("rejected_quotes")
    rejected_payload = (
        {"rejected_quotes": [dict(row) for row in rejected_quotes if isinstance(row, Mapping)]}
        if isinstance(rejected_quotes, list) and any(isinstance(row, Mapping) for row in rejected_quotes)
        else {}
    )
    return unavailable, partial, warnings, {
        "status": evidence_status or "unavailable",
        "freshness_status": freshness_status or "unavailable",
        "trust_status": trust_status or "unavailable",
        "observed_at_utc": freshness.get("observed_at_utc"),
        "dataset_ids": list(freshness.get("dataset_ids") or []),
        "reason_codes": list(freshness.get("reason_codes") or []),
        "retrieved_at_utc": portfolio_evidence.get("retrieved_at_utc"),
        "source_snapshot_id": source_snapshot.get("snapshot_id"),
        "source_observed_at": (
            source_snapshot.get("observed_at")
            or source_snapshot.get("observed_at_utc")
        ),
        **rejected_payload,
    }



POSITION_SIZING_BASIS = "non_option_net_assets_before_assignment_fees.v2"


def assignment_asset_movement(*, option_type: str, shares: int, strike: Decimal, spot_cny: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """Physical delivery changes stock and cash together; fees are separate facts."""
    stock_delta = Decimal(shares if option_type == "put" else -shares)
    cash_delta_native = -strike * stock_delta
    return stock_delta, cash_delta_native, stock_delta * spot_cny


def _direct_quote_unavailable_symbols(portfolio_evidence: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(
        code
        for row in (portfolio_evidence.get("rejected_quotes") or [])
        if isinstance(row, Mapping)
        and row.get("scope") in {"held_baseline", "pm_only_held_direct_unquoted"}
        and (code := canonical_symbol(row.get("code") or row.get("symbol")))
    )


@dataclass(frozen=True)
class _AssignmentBaseline:
    accounts: set[str]
    net: Decimal
    stock_values: dict[str, Decimal]
    stock_shares: dict[str, Decimal]
    reasons: list[str]
    evidence_incomplete: bool
    direct_baselines: set[tuple[str, str]]
    cash_brokers: set[tuple[str, str]]
    quotes_by_symbol: dict[str, Mapping[str, Any]]
    fx_rates_to_cny: Mapping[str, Any] | None
    direct_quote_unavailable_symbols: frozenset[str] = frozenset()


def _prepare_assignment_baseline(
    *, accounts: Sequence[str], portfolio_evidence: Mapping[str, Any],
) -> _AssignmentBaseline:
    selected_accounts = {_text(a).lower() for a in accounts}
    unavailable, partial, warnings, _ = _portfolio_evidence_quality(accounts=accounts, portfolio_evidence=portfolio_evidence)
    reasons = list(warnings) if unavailable or partial else []
    quotes = _quote_map(portfolio_evidence.get("quotes") or [])
    direct_quote_unavailable = _direct_quote_unavailable_symbols(portfolio_evidence)
    holdings = portfolio_evidence.get("holdings") or []
    net = _ZERO
    stock_values: dict[str, Decimal] = {}
    stock_shares: dict[str, Decimal] = {}
    direct_baselines = _direct_broker_baselines(portfolio_evidence)
    cash_brokers: set[tuple[str, str]] = set()
    raw_rates = portfolio_evidence.get("fx_rates_to_cny")
    rates = raw_rates if isinstance(raw_rates, Mapping) else None
    explicit_rates = rates is not None
    for holding in holdings:
        if not isinstance(holding, Mapping) or _text(holding.get("account")).lower() not in selected_accounts:
            continue
        raw_type = _text(holding.get("asset_type") or holding.get("type")).lower()
        if "option" in raw_type:
            continue
        account = _text(holding.get("account")).lower()
        broker = normalize_broker(holding.get("broker")) or _text(holding.get("broker"))
        if holding.get("asset_balance_status") == "unavailable":
            reasons.append(f"{account}/{broker}:cash_asset_balance_unavailable")
        if _asset_category(holding) == "cash" and not unavailable and not partial:
            cash_brokers.add((account, broker))
        symbol = canonical_symbol(holding.get("code"))
        quantity = _decimal(holding.get("quantity"))
        value = _decimal(holding.get("market_value_cny", holding.get("market_value")))
        if quantity is None:
            reasons.append("holding_quantity_missing")
        if raw_type == "cash" and explicit_rates:
            currency = normalize_scan_currency(holding.get("currency"))
            rate = Decimal(1) if currency == "CNY" else _positive(rates.get(f"{currency}CNY"))
            value = quantity * rate if quantity is not None and rate is not None else None
            if value is None:
                reasons.append("cash_fx_evidence_missing")
        if _asset_category(holding) == "stock" and symbol and quantity is not None:
            currency = normalize_scan_currency(holding.get("currency"))
            # Direct broker holdings must not fall back to a same-symbol PM quote when direct pricing was rejected.
            holding_quote = (
                None
                if (account, broker) in direct_baselines and symbol in direct_quote_unavailable
                else quotes.get(symbol)
            )
            if explicit_rates:
                native, quote_error = _quote_native_value(holding_quote, expected_currency=currency)
                rate = Decimal("1") if currency == "CNY" else _positive(rates.get(f"{currency}CNY"))
                stock_errors: list[str] = []
                if quote_error:
                    stock_errors.append(quote_error)
                if rate is None:
                    stock_errors.append("fx_evidence_missing")
                if stock_errors:
                    for item in stock_errors:
                        reasons.append(f"{symbol}:{item}")
                    value = None
                else:
                    value = quantity * native * rate
            else:
                native, spot, _, error = _quote_values(holding_quote, expected_currency=currency)
                if error:
                    reasons.append(f"{symbol}:{error}")
                    value = None
                else:
                    value = quantity * spot
            stock_shares[symbol] = stock_shares.get(symbol, _ZERO) + quantity
            if value is not None:
                stock_values[symbol] = stock_values.get(symbol, _ZERO) + value
        if value is None:
            reasons.append(f"{symbol or 'holding'}:market_value_missing")
        else:
            net += value
    return _AssignmentBaseline(
        selected_accounts, net, stock_values, stock_shares, reasons,
        unavailable or partial, direct_baselines, cash_brokers, quotes, rates,
        direct_quote_unavailable,
    )


def _assignment_delta(
    baseline: _AssignmentBaseline, position: Mapping[str, Any], reasons: list[str],
) -> tuple[str | None, bool, tuple[Decimal, Decimal, Decimal] | None]:
    if not isinstance(position, Mapping):
        reasons.append("assignment_row_invalid")
        return None, False, None
    account = _text(position.get("account")).lower()
    if account not in baseline.accounts or _text(position.get("status")).lower() != "open" or _text(position.get("side")).lower() != "short":
        return None, False, None
    option_type = _text(position.get("option_type")).lower()
    if option_type not in {"put", "call"}:
        return None, False, None
    symbol = canonical_symbol(position.get("symbol"))
    currency = normalize_scan_currency(position.get("currency"))
    broker = normalize_broker(position.get("broker")) or _text(position.get("broker"))
    count, multiplier, strike = _integer(position.get("contracts_open")), _integer(position.get("multiplier")), _positive(position.get("strike"))
    quote = (
        None
        if (account, broker) in baseline.direct_baselines and symbol in baseline.direct_quote_unavailable_symbols
        else baseline.quotes_by_symbol.get(symbol)
    )
    rates = baseline.fx_rates_to_cny
    if rates is not None:
        native, error = _quote_native_value(quote, expected_currency=currency)
        rate = Decimal(1) if currency == "CNY" else _positive(rates.get(f"{currency}CNY"))
        spot = native * rate if native is not None and rate is not None else None
    else:
        native, spot, quoted_rate, error = _quote_values(quote, expected_currency=currency)
        rate = Decimal(1) if currency == "CNY" else quoted_rate
    unknown_stock = ((broker in {"富途", "长桥"} and (account, broker) not in baseline.direct_baselines)
            or (broker not in {"富途", "长桥"} and (account, broker) not in baseline.cash_brokers))
    if unknown_stock:
        reasons.append(f"{account}/{broker}:terminal_baseline_missing")
    if position.get("state_warning"):
        reasons.append(f"{symbol}:option_state_warning")
    if position.get("lifecycle_state") == "conflict" or position.get("reason_state") == "conflict":
        reasons.append(f"{symbol}:option_lifecycle_conflict")
    for key in ("pending_close_contracts_by_lot", "reserved_contracts_by_lot"):
        pending = position.get(key)
        if isinstance(pending, Mapping) and any(_positive(value) is not None for value in pending.values()):
            reasons.append(f"{symbol}:option_close_settlement_pending")
    if not symbol or not currency or not broker or count is None or multiplier is None or strike is None or spot is None or rate is None or error:
        reasons.append(f"{symbol or 'option'}:assignment_inputs_missing")
        return symbol, unknown_stock, None
    delta_shares, delta_cash, delta_value = assignment_asset_movement(option_type=option_type, shares=contract_share_quantity(count, multiplier), strike=strike, spot_cny=spot)
    return symbol, unknown_stock, (delta_value + delta_cash * rate, delta_shares, delta_value)


def _projection_reasons(
    reasons: list[str], net: Decimal, baseline: _AssignmentBaseline,
) -> list[str]:
    if baseline.evidence_incomplete:
        reasons.append("portfolio_evidence_incomplete")
    if not reasons and net <= 0:
        reasons.append("non_positive_net_assets")
    return _dedupe_warnings(reasons)


def _projection_net(
    baseline: _AssignmentBaseline, candidate_net_premium_cny: Any, reasons: list[str],
) -> Decimal:
    premium = _decimal(candidate_net_premium_cny)
    if premium is None:
        reasons.append("candidate_net_premium_missing")
        return baseline.net
    return baseline.net + premium


def _project_assignment_assets(
    baseline: _AssignmentBaseline, option_positions: Sequence[Mapping[str, Any]],
    candidate_net_premium_cny: Any = 0,
) -> dict[str, Any]:
    reasons = baseline.reasons.copy()
    net = _projection_net(baseline, candidate_net_premium_cny, reasons)
    stock_values = baseline.stock_values.copy()
    stock_shares = baseline.stock_shares.copy()
    unknown_stock_symbols: set[str] = set()
    for position in option_positions:
        symbol, unknown_stock, movement = _assignment_delta(baseline, position, reasons)
        if unknown_stock and symbol:
            unknown_stock_symbols.add(symbol)
            stock_values.setdefault(symbol, _ZERO)
        if movement is not None:
            delta_net, delta_shares, delta_value = movement
            net += delta_net
            stock_shares[symbol] = stock_shares.get(symbol, _ZERO) + delta_shares
            stock_values[symbol] = stock_values.get(symbol, _ZERO) + delta_value
    complete = not reasons and not baseline.evidence_incomplete
    return {
        "basis": POSITION_SIZING_BASIS,
        "net_assets_cny": _money(net) if complete else None,
        "stock_value_cny_by_symbol": {code: _money(value) if complete else None for code, value in stock_values.items()},
        "stock_shares_by_symbol": {
            code: None if code in unknown_stock_symbols else _quantity(stock_shares[code])
            for code in sorted(stock_shares.keys() | unknown_stock_symbols)
        },
        "weight_of_net_assets_by_symbol": {code: _rate(value / net) if complete and net > 0 else None for code, value in stock_values.items()},
        "unavailable_reasons": _projection_reasons(reasons, net, baseline),
    }


def project_non_option_assignment_assets(
    *, accounts: Sequence[str], portfolio_evidence: Mapping[str, Any],
    option_positions: Sequence[Mapping[str, Any]], candidate_net_premium_cny: Any = 0,
) -> dict[str, Any]:
    """Signed non-option net assets before assignment fees, with frozen prices."""
    baseline = _prepare_assignment_baseline(accounts=accounts, portfolio_evidence=portfolio_evidence)
    return _project_assignment_assets(baseline, option_positions, candidate_net_premium_cny)


@dataclass(frozen=True)
class _SymbolAssignmentProjection:
    baseline: _AssignmentBaseline
    net: Decimal
    stock_value: Decimal
    reasons: tuple[str, ...]
    net_deltas: tuple[Decimal, ...]
    min_exponent: int
    max_adjusted: int
    carry_digits: int

    @cached_property
    def facts(self) -> tuple[str | None, str | None, list[str]]:
        return self._facts(self.net, self.stock_value, [*self.baseline.reasons, *self.reasons])

    def _facts(
        self, net: Decimal, stock_value: Decimal, reasons: list[str],
    ) -> tuple[str | None, str | None, list[str]]:
        complete = not reasons and not self.baseline.evidence_incomplete
        return (
            _money(net) if complete else None,
            _rate(stock_value / net) if complete and net > 0 else None,
            _projection_reasons(reasons, net, self.baseline),
        )

    def with_candidate(
        self, candidate: Mapping[str, Any], candidate_net_premium_cny: Any,
    ) -> tuple[str | None, str | None, list[str]]:
        reasons = self.baseline.reasons.copy()
        premium = _decimal(candidate_net_premium_cny)
        if premium is None:
            reasons.append("candidate_net_premium_missing")
            net = self.net
        else:
            # The original sum applies premium before the assignment deltas.
            # Reordering is exact only if every intermediate sum fits the context.
            context = getcontext()
            lowest = min(self.min_exponent, premium.as_tuple().exponent)
            highest = max(self.max_adjusted, premium.adjusted()) + self.carry_digits
            if (lowest >= context.Emin and highest <= context.Emax
                    and highest - lowest < context.prec and not context.clamp):
                net = self.net + premium
            else:
                net = self.baseline.net + premium
                for delta in self.net_deltas:
                    net += delta
        reasons.extend(self.reasons)
        _, _, movement = _assignment_delta(self.baseline, candidate, reasons)
        stock_value = self.stock_value
        if movement is not None:
            delta_net, _, delta_value = movement
            net += delta_net
            stock_value += delta_value
        return self._facts(net, stock_value, reasons)


def _prepare_symbol_assignment(
    baseline: _AssignmentBaseline, symbol: str | None,
    positions: Sequence[Mapping[str, Any]],
) -> _SymbolAssignmentProjection:
    net = baseline.net + _ZERO
    stock_value = baseline.stock_values.get(symbol, _ZERO)
    reasons: list[str] = []
    deltas: list[Decimal] = []
    for position in positions:
        position_symbol, _, movement = _assignment_delta(baseline, position, reasons)
        if movement is not None:
            delta_net, _, delta_value = movement
            net += delta_net
            if position_symbol == symbol:
                stock_value += delta_value
            deltas.append(delta_net)
    terms = (baseline.net, _ZERO, *deltas)
    return _SymbolAssignmentProjection(
        baseline, net, stock_value, tuple(reasons), tuple(deltas),
        min(value.as_tuple().exponent for value in terms),
        # Allow enough carry digits for the sum of all terms plus the candidate premium.
        max(value.adjusted() for value in terms), len(str(len(terms) + 1)),
    )



def project_assignment_scenario(
    *,
    accounts: Sequence[str],
    portfolio_evidence: Mapping[str, Any],
    option_positions: Sequence[Mapping[str, Any]],
    snapshot: Mapping[str, Any],
    scenario: str = "all_short",
) -> dict[str, Any]:
    """Project the selected open short puts/calls as physically assigned.

    The function has no I/O and never reads or mutates ledgers. Long options are
    intentionally outside both its input contract and its output.
    """

    normalized_accounts = list(dict.fromkeys(_text(item).lower() for item in accounts if _text(item)))
    selected_positions = select_assignment_positions(
        option_positions, accounts=normalized_accounts, scenario=scenario,
    )
    unavailable, partial, warnings, evidence_quality = _portfolio_evidence_quality(
        accounts=normalized_accounts,
        portfolio_evidence=portfolio_evidence,
    )

    holdings = [
        dict(row)
        for row in (portfolio_evidence.get("holdings") or [])
        if isinstance(row, Mapping) and _text(row.get("account")).lower() in normalized_accounts
    ]
    quotes = _quote_map(
        [row for row in (portfolio_evidence.get("quotes") or []) if isinstance(row, Mapping)]
    )

    direct_baselines = _direct_broker_baselines(portfolio_evidence)
    direct_quote_unavailable = _direct_quote_unavailable_symbols(portfolio_evidence)

    def has_baseline(account: str, broker: str) -> bool:
        return (account, broker) in direct_baselines

    cash_rows: list[dict[str, Any]] = []
    security_groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    distribution_incomplete = unavailable
    for index, holding in enumerate(holdings):
        raw_type = _text(holding.get("asset_type") or holding.get("type")).lower()
        if "option" in raw_type:
            continue
        account = _text(holding.get("account")).lower()
        broker = normalize_broker(holding.get("broker")) or _text(holding.get("broker"))
        code = canonical_symbol(holding.get("code")) or _text(holding.get("code")).upper()
        quantity = _decimal(holding.get("quantity"))
        category = _asset_category(holding)
        market_value = _decimal(
            holding.get("market_value_cny")
            if "market_value_cny" in holding
            else holding.get("market_value")
        )
        if not code or quantity is None:
            warnings.append(f"holding[{index}]: invalid code or quantity; row skipped")
            partial = True
            distribution_incomplete = True
            continue
        if quantity != 0 and market_value is None:
            warnings.append(f"{account}/{code}: CNY market value missing")
            partial = True
            distribution_incomplete = True
        row = {
            **holding,
            "account": account,
            "broker": broker,
            "code": code,
            "quantity_decimal": quantity,
            "market_value_decimal": market_value,
            "category": category,
        }
        if category == "cash":
            cash_rows.append(row)
            continue
        key = (account, broker, code)
        grouped = security_groups.setdefault(
            key,
            {
                "account": account,
                "broker": broker,
                "code": code,
                "name": _text(holding.get("name")) or code,
                "category": category,
                "opening_shares": _ZERO,
                "opening_market_value_cny": _ZERO,
                "opening_value_complete": True,
            },
        )
        grouped["opening_shares"] += quantity
        if market_value is None:
            grouped["opening_value_complete"] = False
        else:
            grouped["opening_market_value_cny"] += market_value

    starting_cash = _ZERO
    capacity_unavailable_accounts = set(portfolio_evidence.get("capacity_cash_unavailable_accounts") or [])
    cash_complete = not unavailable and not capacity_unavailable_accounts
    cash_components: list[dict[str, Any]] = []
    capacity_cash_rows = cash_rows
    if "capacity_cash_holdings" in portfolio_evidence:
        capacity_cash_rows = []
        raw_capacity_cash = portfolio_evidence["capacity_cash_holdings"]
        if not isinstance(raw_capacity_cash, list) or not raw_capacity_cash:
            cash_complete = False
            raw_capacity_cash = []
        for row in raw_capacity_cash:
            if not isinstance(row, Mapping):
                cash_complete = False
                continue
            account, broker = _text(row.get("account")).lower(), normalize_broker(row.get("broker"))
            quantity, value = _decimal(row.get("quantity")), _decimal(row.get("market_value_cny"))
            if account not in normalized_accounts or not has_baseline(account, broker) or quantity is None:
                cash_complete = False
                continue
            capacity_cash_rows.append({**row, "account": account, "broker": broker,
                                       "quantity_decimal": quantity, "market_value_decimal": value})
    cash_buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in cash_rows:
        currency = normalize_scan_currency(row.get("currency")) or _text(row.get("currency")).upper()
        bucket_key = (row["account"], row["broker"], currency)
        bucket = cash_buckets.setdefault(
            bucket_key,
            {"quantity_native": _ZERO, "opening_value_cny": _ZERO, "complete": True},
        )
        bucket["quantity_native"] += row["quantity_decimal"]
        value = row["market_value_decimal"]
        if value is None or row.get("asset_balance_status") == "unavailable":
            bucket["complete"] = False
        else:
            bucket["opening_value_cny"] += value
    for row in capacity_cash_rows:
        currency = normalize_scan_currency(row.get("currency"))
        value = row["market_value_decimal"]
        if has_baseline(row["account"], row["broker"]):
            if value is None:
                cash_complete = False
            else:
                starting_cash += value
            cash_components.append(
                {
                    "account": row["account"],
                    "broker": row["broker"],
                    "code": row["code"],
                    "asset_type": _text(row.get("asset_type") or row.get("type")).lower(),
                    "currency": currency,
                    "quantity_native": _quantity(row["quantity_decimal"]),
                    "value_cny": _money(value),
                }
            )

    explicit_fx = portfolio_evidence.get("fx_rates_to_cny")
    has_explicit_fx = isinstance(explicit_fx, Mapping)
    capacity_fx = portfolio_evidence.get("capacity_fx_rates_to_cny")

    def rate_for(currency: str, quote: Mapping[str, Any] | None = None) -> Decimal | None:
        if currency == "CNY":
            return Decimal(1)
        if has_explicit_fx:
            return _positive(explicit_fx.get(f"{currency}CNY"))
        return _positive(quote.get("exchange_rate_to_cny")) if isinstance(quote, Mapping) else None

    assignment_rows: list[dict[str, Any]] = []
    fee_items: list[dict[str, Any]] = []
    changes: dict[tuple[str, str, str], dict[str, Any]] = {}
    put_outflow = _ZERO
    call_inflow = _ZERO
    known_fees = _ZERO
    fees_complete = not unavailable
    all_fees_complete = not unavailable
    assignment_cash_complete = not unavailable
    cash_adjustments: dict[tuple[str, str, str], dict[str, Any]] = {}
    unknown_cash_buckets: set[tuple[str, str, str]] = set()
    expiry_accumulator: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "put_outflow_cny": _ZERO,
            "call_inflow_cny": _ZERO,
            "known_fees_cny": _ZERO,
            "fees_complete": True,
            "assignments": 0,
        }
    )

    capacity_fx_complete = True
    if isinstance(capacity_fx, Mapping):
        required_currencies = {
            normalize_scan_currency(row.get("currency"))
            for row in capacity_cash_rows
            if has_baseline(row["account"], row["broker"]) and row["quantity_decimal"] != 0
        } | {
            normalize_scan_currency(row.get("currency"))
            for row in selected_positions
            if has_baseline(_text(row.get("account")).lower(), normalize_broker(row.get("broker")))
        }
        capacity_fx_complete = all(
            currency == "CNY" or _positive(capacity_fx.get(f"{currency}CNY")) is not None
            for currency in required_currencies
        )
        if not capacity_fx_complete:
            warnings.append("cash_coverage_fx_unavailable")
            partial = True

    for index, option in enumerate(selected_positions):
        account = _text(option.get("account")).lower()
        broker = normalize_broker(option.get("broker")) or _text(option.get("broker"))
        is_futu = broker == "富途"
        baseline_available = has_baseline(account, broker)
        symbol = canonical_symbol(option.get("symbol"))
        option_type = _text(option.get("option_type")).lower()
        state_warning = _text(option.get("state_warning"))
        if state_warning:
            warnings.append(
                f"{account}/{symbol or option.get('record_id') or index}: {state_warning}"
            )
            partial = True
        contracts = _integer(option.get("contracts_open"))
        multiplier = _integer(option.get("multiplier"))
        strike = _positive(option.get("strike"))
        currency = normalize_scan_currency(option.get("currency"))
        expiration = _text(option.get("expiration_ymd") or option.get("expiration"))[:10]
        if (
            not symbol
            or contracts is None
            or multiplier is None
            or strike is None
            or not currency
            or not expiration
        ):
            warnings.append(f"option[{index}]: required assignment inputs missing; row skipped")
            partial = True
            if baseline_available:
                assignment_cash_complete = False
            all_fees_complete = False
            if baseline_available:
                fees_complete = False
            continue

        quote = (
            None
            if not baseline_available or symbol in direct_quote_unavailable
            else quotes.get(symbol)
        )
        if baseline_available:
            spot_native, _quoted_cny, _quoted_rate, quote_error = _quote_values(
                quote, expected_currency=currency,
            )
            exchange_rate = rate_for(currency, quote)
            spot_cny = spot_native * exchange_rate if spot_native is not None and exchange_rate is not None else None
            if quote_error:
                warnings.append(f"{account}/{symbol}: {quote_error}")
                partial = True
            if exchange_rate is None:
                warnings.append(f"{account}/{symbol}: fx_evidence_missing")
                assignment_cash_complete = False
        else:
            spot_native = spot_cny = exchange_rate = None
            distribution_incomplete = True
            partial = True
            warnings.append(f"{account}/{broker}/{symbol}: terminal baseline unavailable")
            unknown_cash_buckets.add((account, broker, currency))
        if spot_cny is None:
            distribution_incomplete = True
        shares = contract_share_quantity(contracts, multiplier)
        principal_native = strike * shares
        principal_cny = principal_native * exchange_rate if exchange_rate is not None else None
        stock_delta = Decimal(shares if option_type == "put" else -shares)
        cash_delta_native = -principal_native if option_type == "put" else principal_native
        if spot_cny is not None and exchange_rate is not None:
            stock_delta, cash_delta_native, _ = assignment_asset_movement(
                option_type=option_type, shares=shares, strike=strike, spot_cny=spot_cny,
            )
        cash_delta_cny = (
            cash_delta_native * exchange_rate if exchange_rate is not None else None
        )
        stock_value_delta_cny = stock_delta * spot_cny if spot_cny is not None else None

        fee_fact: dict[str, Any]
        fee_cny: Decimal | None
        fee_complete: bool
        if not is_futu:
            fee_fact, fee_cny, fee_complete = _fee_fact(
                option,
                shares=shares,
                strike=strike,
                currency=currency,
                exchange_rate=Decimal(1),
                option_type=option_type,
            )
        elif exchange_rate is None:
            fee_fact = {
                "status": "missing",
                "basis": "assignment_at_strike",
                "calculator": "domain.domain.fee_calc.calc_futu_stock_fee",
                "currency": currency,
                "is_sell": option_type == "call",
                "shares": shares,
                "strike": _native_money(strike),
                "estimated_stock_fee_native": None,
                "fee_native": None,
                "fee_cny": None,
                "reason": "fx_evidence_missing",
            }
            fee_cny = None
            fee_complete = False
        else:
            fee_fact, fee_cny, fee_complete = _fee_fact(
                option,
                shares=shares,
                strike=strike,
                currency=currency,
                exchange_rate=exchange_rate,
                option_type=option_type,
            )
        fee_item = {
            "record_id": option.get("record_id"),
            "account": account,
            "broker": broker,
            "symbol": symbol,
            "option_type": option_type,
            **fee_fact,
        }
        fee_items.append(fee_item)
        if fee_cny is not None and baseline_available:
            known_fees += fee_cny
        if not fee_complete:
            all_fees_complete = False
            if baseline_available:
                fees_complete = False
            partial = True

        if baseline_available:
            if principal_cny is not None:
                if option_type == "put":
                    put_outflow += principal_cny
                else:
                    call_inflow += principal_cny
            else:
                assignment_cash_complete = False
            expiry = expiry_accumulator[expiration]
            expiry["assignments"] += 1
            if principal_cny is None:
                expiry["cash_complete"] = False
            elif option_type == "put":
                expiry["put_outflow_cny"] += principal_cny
            else:
                expiry["call_inflow_cny"] += principal_cny
            if fee_cny is not None:
                expiry["known_fees_cny"] += fee_cny
            if not fee_complete:
                expiry["fees_complete"] = False
            adjustment = cash_adjustments.setdefault(
                (account, broker, currency),
                {"delta_native": _ZERO, "known_fee_native": _ZERO, "fees_complete": True, "rate_to_cny": exchange_rate},
            )
            adjustment["delta_native"] += cash_delta_native
            if adjustment["rate_to_cny"] is None:
                adjustment["rate_to_cny"] = exchange_rate
            if fee_complete:
                adjustment["known_fee_native"] += _decimal(fee_fact.get("fee_native")) or _ZERO
            else:
                adjustment["fees_complete"] = False

        change_key = (account, broker, symbol)
        change = changes.setdefault(
            change_key,
            {
                "account": account,
                "broker": broker,
                "code": symbol,
                "put_assigned_shares": _ZERO,
                "call_assigned_shares": _ZERO,
                "spot_native": spot_native,
                "spot_cny": spot_cny,
                "currency": currency,
                "quote": quote,
            },
        )
        if option_type == "put":
            change["put_assigned_shares"] += Decimal(shares)
        else:
            change["call_assigned_shares"] += Decimal(shares)
        if change.get("spot_cny") is None and spot_cny is not None:
            change["spot_native"] = spot_native
            change["spot_cny"] = spot_cny
            change["quote"] = quote

        assignment_rows.append(
            {
                "record_id": option.get("record_id"),
                "account": account,
                "broker": broker,
                "symbol": symbol,
                "option_type": option_type,
                "expiration": expiration,
                "contracts_open": contracts,
                "multiplier": multiplier,
                "assigned_shares": shares,
                "strike_native": _native_money(strike),
                "spot_native": _native_money(spot_native),
                "currency": currency,
                "fx_to_cny": _rate(exchange_rate),
                "principal_native": _native_money(principal_native),
                "principal_cny": _money(principal_cny),
                "cash_delta_native": _native_money(cash_delta_native),
                "cash_delta_cny": _money(cash_delta_cny),
                "stock_delta_shares": _quantity(stock_delta),
                "stock_value_delta_cny": _money(stock_value_delta_cny),
                "fee": fee_fact,
                "quote": {
                    "source": quote.get("source") if isinstance(quote, Mapping) else None,
                    "source_chain": list(quote.get("source_chain") or [])
                    if isinstance(quote, Mapping)
                    else [],
                    "observed_at": quote.get("observed_at") if isinstance(quote, Mapping) else None,
                    "is_stale": bool(quote.get("is_stale")) if isinstance(quote, Mapping) else None,
                },
            }
        )

    position_changes: list[dict[str, Any]] = []
    for key in sorted(changes):
        change = changes[key]
        existing = security_groups.get(key)
        baseline_available = has_baseline(key[0], key[1])
        opening_shares = (existing["opening_shares"] if existing else _ZERO) if baseline_available else None
        ending_shares = (
            opening_shares + change["put_assigned_shares"] - change["call_assigned_shares"]
            if baseline_available else None
        )
        spot_cny = change.get("spot_cny") if baseline_available else None
        if spot_cny is None or ending_shares is None:
            ending_value = None
            distribution_incomplete = True
        else:
            ending_value = ending_shares * spot_cny
        opening_value = (
            existing["opening_market_value_cny"]
            if existing and existing["opening_value_complete"] and baseline_available
            else (opening_shares * spot_cny if spot_cny is not None and baseline_available else None)
        )
        category = existing["category"] if existing else "stock"
        security_groups[key] = {
            **(existing or {}),
            "account": key[0],
            "broker": key[1],
            "code": key[2],
            "name": (existing or {}).get("name") or key[2],
            "category": category,
            "opening_shares": opening_shares,
            "ending_shares": ending_shares,
            "ending_market_value_cny": ending_value,
            "impacted": True,
        }
        position_changes.append(
            {
                "account": key[0],
                "broker": key[1],
                "code": key[2],
                "category": category,
                "currency": change.get("currency"),
                "opening_shares": _quantity(opening_shares),
                "put_assigned_shares": _quantity(change["put_assigned_shares"]),
                "call_assigned_shares": _quantity(change["call_assigned_shares"]),
                "ending_shares": _quantity(ending_shares),
                "spot_native": _native_money(change.get("spot_native")),
                "spot_cny": _money(spot_cny),
                "opening_market_value_cny": _money(opening_value),
                "ending_market_value_cny": _money(ending_value),
                "liability_kind": "short_stock" if ending_shares is not None and ending_shares < 0 else None,
            }
        )

    cash_base_complete = cash_complete and assignment_cash_complete
    ending_cash_gross = (
        starting_cash - put_outflow + call_inflow if cash_base_complete else None
    )
    ending_cash_net = (
        ending_cash_gross - known_fees
        if ending_cash_gross is not None and fees_complete
        else None
    )
    conservative_cash_net = (
        starting_cash - put_outflow - known_fees
        if cash_base_complete and fees_complete
        else None
    )

    account_cash: dict[str, dict[str, Any]] = {
        account: {
            "opening_cash_mmf_cny": _ZERO,
            "opening_complete": not unavailable and account not in capacity_unavailable_accounts and not ("capacity_cash_holdings" in portfolio_evidence and not capacity_cash_rows),
            "put_outflow_cny": _ZERO,
            "call_inflow_cny": _ZERO,
            "known_fees_cny": _ZERO,
            "fees_complete": not unavailable,
            "cash_complete": not unavailable and account not in capacity_unavailable_accounts and not ("capacity_cash_holdings" in portfolio_evidence and not capacity_cash_rows),
            "cash_components": [],
        }
        for account in normalized_accounts
    }
    for component, row in zip(cash_components, (item for item in capacity_cash_rows if has_baseline(item["account"], item["broker"]))):
        bucket = account_cash[component["account"]]
        bucket["cash_components"].append(component)
        value = row["market_value_decimal"]
        if value is None:
            bucket["opening_complete"] = False
        else:
            bucket["opening_cash_mmf_cny"] += value
    for assignment, fee_item in zip(assignment_rows, fee_items):
        if not has_baseline(assignment["account"], assignment["broker"]):
            continue
        bucket = account_cash[assignment["account"]]
        principal_cny = _decimal(assignment.get("principal_cny"))
        if principal_cny is None:
            bucket["cash_complete"] = False
        elif assignment["option_type"] == "put":
            bucket["put_outflow_cny"] += principal_cny
        else:
            bucket["call_inflow_cny"] += principal_cny
        fee_cny = _decimal(fee_item.get("fee_cny"))
        if fee_cny is not None:
            bucket["known_fees_cny"] += fee_cny
        if fee_item.get("status") != "estimated":
            bucket["fees_complete"] = False

    account_breakdown: list[dict[str, Any]] = []
    for account in normalized_accounts:
        bucket = account_cash[account]
        account_gross = (
            bucket["opening_cash_mmf_cny"]
            - bucket["put_outflow_cny"]
            + bucket["call_inflow_cny"]
            if bucket["opening_complete"] and bucket["cash_complete"]
            else None
        )
        account_net = (
            account_gross - bucket["known_fees_cny"]
            if account_gross is not None and bucket["fees_complete"]
            else None
        )
        short_stock_liability = sum(
            abs(_decimal(row.get("ending_market_value_cny")) or _ZERO)
            for row in position_changes
            if row["account"] == account
            and _decimal(row.get("ending_market_value_cny")) is not None
            and (_decimal(row.get("ending_market_value_cny")) or _ZERO) < 0
        )
        account_breakdown.append(
            {
                "account": account,
                "opening_cash_mmf_cny": _money(
                    bucket["opening_cash_mmf_cny"] if bucket["opening_complete"] else None
                ),
                "put_assignment_outflow_cny": _money(
                    bucket["put_outflow_cny"] if bucket["cash_complete"] else None
                ),
                "call_assignment_inflow_cny": _money(
                    bucket["call_inflow_cny"] if bucket["cash_complete"] else None
                ),
                "known_estimated_fees_cny": _money(bucket["known_fees_cny"]),
                "fees_complete": bucket["fees_complete"],
                "ending_cash_gross_cny": _money(account_gross),
                "ending_cash_net_estimated_cny": _money(account_net),
                "funding_gap_cny": _money(max(_ZERO, -account_net)) if account_net is not None else None,
                "short_stock_liability_cny": _money(short_stock_liability),
                "cash_components": bucket["cash_components"],
            }
        )

    expiry_ladder: list[dict[str, Any]] = []
    cumulative_put = _ZERO
    cumulative_call = _ZERO
    cumulative_fees = _ZERO
    cumulative_complete = cash_complete
    cumulative_fee_complete = True
    for expiration in sorted(expiry_accumulator):
        values = expiry_accumulator[expiration]
        cumulative_put += values["put_outflow_cny"]
        cumulative_call += values["call_inflow_cny"]
        cumulative_fees += values["known_fees_cny"]
        cumulative_complete = cumulative_complete and values.get("cash_complete", True)
        cumulative_fee_complete = cumulative_fee_complete and values["fees_complete"]
        ladder_gross = (
            starting_cash - cumulative_put + cumulative_call
            if cumulative_complete
            else None
        )
        ladder_net = (
            ladder_gross - cumulative_fees
            if ladder_gross is not None and cumulative_fee_complete
            else None
        )
        expiry_ladder.append(
            {
                "expiration": expiration,
                "assignments": values["assignments"],
                "put_outflow_cny": _money(values["put_outflow_cny"]),
                "call_inflow_cny": _money(values["call_inflow_cny"]),
                "known_estimated_fees_cny": _money(values["known_fees_cny"]),
                "fees_complete": values["fees_complete"],
                "cumulative_put_outflow_cny": _money(cumulative_put),
                "cumulative_call_inflow_cny": _money(cumulative_call),
                "projected_ending_cash_net_cny": _money(ladder_net),
                "funding_gap_cny": _money(max(_ZERO, -ladder_net))
                if ladder_net is not None
                else None,
                "basis": "current_snapshot_fx_and_spot; early_assignment_not_modeled",
            }
        )

    if not capacity_fx_complete:
        for row in account_breakdown:
            for key in (
                "opening_cash_mmf_cny", "put_assignment_outflow_cny", "call_assignment_inflow_cny",
                "known_estimated_fees_cny", "ending_cash_gross_cny",
                "ending_cash_net_estimated_cny", "funding_gap_cny",
            ):
                row[key] = None
        for row in expiry_ladder:
            for key in (
                "put_outflow_cny", "call_inflow_cny", "known_estimated_fees_cny",
                "cumulative_put_outflow_cny", "cumulative_call_inflow_cny",
                "projected_ending_cash_net_cny", "funding_gap_cny",
            ):
                row[key] = None

    distribution_rows: list[dict[str, Any]] = []
    for key in sorted(security_groups):
        row = security_groups[key]
        if row.get("impacted"):
            value = row.get("ending_market_value_cny")
            shares = row.get("ending_shares")
        else:
            value = (
                row["opening_market_value_cny"]
                if row["opening_value_complete"]
                else None
            )
            shares = row["opening_shares"]
        if value is None:
            distribution_incomplete = True
        distribution_rows.append(
            {
                "account": row["account"],
                "broker": row["broker"],
                "code": row["code"],
                "name": row["name"],
                "category": row["category"],
                "quantity": _quantity(shares),
                "value_cny": _money(value),
                "_value": value,
            }
        )
    for key in sorted(set(cash_buckets) | set(cash_adjustments) | unknown_cash_buckets):
        account, broker, currency = key
        opening = cash_buckets.get(key)
        adjustment = cash_adjustments.get(key)
        opening_native = opening["quantity_native"] if opening else _ZERO
        ending_native = opening_native + (adjustment["delta_native"] if adjustment else _ZERO)
        if adjustment and adjustment["fees_complete"]:
            ending_native -= adjustment["known_fee_native"]
        if key in unknown_cash_buckets or (opening and not opening["complete"]):
            value = None
        elif adjustment:
            rate = adjustment["rate_to_cny"] or rate_for(currency)
            value = ending_native * rate if rate is not None and adjustment["fees_complete"] else None
        else:
            value = opening["opening_value_cny"] if opening else None
        if value is None:
            distribution_incomplete = True
        distribution_rows.append(
            {
                "account": account,
                "broker": broker,
                "currency": currency,
                "code": "CASH+MMF",
                "name": "现金及货币基金（指派后）",
                "category": "cash",
                "quantity": _quantity(ending_native) if value is not None else None,
                "value_cny": _money(value),
                "_value": value,
            }
        )

    by_code_map: dict[tuple[str, str], Decimal | None] = {}
    by_code_meta: dict[tuple[str, str], dict[str, Any]] = {}
    for row in distribution_rows:
        key = (row["category"], row["code"])
        by_code_meta.setdefault(
            key,
            {
                "category": row["category"],
                "code": row["code"],
                "name": row["name"],
            },
        )
        value = row["_value"]
        if key not in by_code_map:
            by_code_map[key] = value
        elif by_code_map[key] is None or value is None:
            by_code_map[key] = None
        else:
            by_code_map[key] = by_code_map[key] + value

    complete_values = not distribution_incomplete and all(
        value is not None for value in by_code_map.values()
    )
    gross_assets = (
        sum((row["_value"] for row in distribution_rows if row["_value"] is not None and row["_value"] > 0), _ZERO)
        if complete_values
        else None
    )
    liabilities = (
        sum((-row["_value"] for row in distribution_rows if row["_value"] is not None and row["_value"] < 0), _ZERO)
        if complete_values
        else None
    )
    net_assets = gross_assets - liabilities if gross_assets is not None and liabilities is not None else None

    by_code: list[dict[str, Any]] = []
    liability_rows: list[dict[str, Any]] = []
    for key in sorted(by_code_map):
        value = by_code_map[key]
        meta = by_code_meta[key]
        item = {
            **meta,
            "value_cny": _money(value),
            "weight_of_gross_assets": (
                _rate(value / gross_assets)
                if value is not None and value > 0 and gross_assets is not None and gross_assets > 0
                else None
            ),
        }
        by_code.append(item)
    for row in distribution_rows:
        value = row["_value"]
        if value is not None and value < 0:
            liability_rows.append(
                {
                    "account": row["account"],
                    "broker": row["broker"],
                    "currency": row.get("currency"),
                    "category": row["category"],
                    "code": row["code"],
                    "name": row["name"],
                    "liability_cny": _money(-value),
                    "kind": "funding" if row["category"] == "cash" else "short_position",
                }
            )

    by_category_map: dict[str, Decimal | None] = {}
    for (category, _code), value in by_code_map.items():
        if category not in by_category_map:
            by_category_map[category] = value
        elif by_category_map[category] is None or value is None:
            by_category_map[category] = None
        else:
            by_category_map[category] = by_category_map[category] + value
    by_category = [
        {
            "category": category,
            "value_cny": _money(value),
            "weight_of_gross_assets": (
                _rate(value / gross_assets)
                if value is not None and value > 0 and gross_assets is not None and gross_assets > 0
                else None
            ),
        }
        for category, value in sorted(by_category_map.items())
    ]

    if distribution_incomplete or not cash_complete:
        partial = True
    if capacity_unavailable_accounts:
        cap_reasons = (
            portfolio_evidence.get("capacity_cash_unavailable_reasons")
            if isinstance(portfolio_evidence.get("capacity_cash_unavailable_reasons"), Mapping)
            else {}
        )
        for acct_unavail in sorted(capacity_unavailable_accounts):
            reason_detail = str(cap_reasons.get(acct_unavail) or "").strip()
            msg = (
                f"{acct_unavail}: Futu cash capacity unavailable ({reason_detail})"
                if reason_detail
                else f"{acct_unavail}: cash capacity unavailable"
            )
            if msg not in warnings:
                warnings.append(msg)
    fee_status = "complete" if all_fees_complete else "partial"
    missing_fee_count = sum(1 for item in fee_items if item.get("status") == "missing")
    status = _status_from(unavailable=unavailable, partial=partial)
    deduped_warnings = _dedupe_warnings(warnings)

    fx_facts: list[dict[str, Any]] = []
    seen_fx: set[tuple[str, str | None, str | None]] = set()
    fx_observation = portfolio_evidence.get("fx_observation")
    if has_explicit_fx:
        observed_pairs = fx_observation.get("pairs") if isinstance(fx_observation, Mapping) else None
        for pair, raw_rate in explicit_fx.items():
            if not str(pair).endswith("CNY"):
                continue
            rate_value = _positive(raw_rate)
            if rate_value is not None:
                pair_observation = observed_pairs.get(pair) if isinstance(observed_pairs, Mapping) and isinstance(observed_pairs.get(pair), Mapping) else {}
                fx_facts.append({
                    "currency": str(pair)[:-3],
                    "rate_to_cny": _rate(rate_value),
                    "source": pair_observation.get("source"),
                    "observed_at": pair_observation.get("quote_at_utc"),
                    "quality": pair_observation.get("quality") or "unverified",
                })
    else:
        for quote in quotes.values():
            currency = normalize_scan_currency(quote.get("currency"))
            rate_value = (
                Decimal("1")
                if currency == "CNY"
                else _positive(
                    quote.get("exchange_rate_to_cny")
                    if "exchange_rate_to_cny" in quote
                    else quote.get("exchange_rate")
                )
            )
            key = (currency, _text(quote.get("source")) or None, _text(quote.get("observed_at")) or None)
            if not currency or rate_value is None or key in seen_fx:
                continue
            seen_fx.add(key)
            fx_facts.append(
                {
                    "currency": currency,
                    "rate_to_cny": _rate(rate_value),
                    "source": quote.get("source"),
                    "observed_at": quote.get("observed_at"),
                    "quality": "stale" if quote.get("is_stale") else "current",
                }
            )

    return {
        "position_sizing": project_non_option_assignment_assets(accounts=normalized_accounts, portfolio_evidence=portfolio_evidence, option_positions=selected_positions),
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "scope": {
            "accounts": normalized_accounts,
            "scenario": _SCENARIO_SCOPE[scenario],
            "report_name": "指派后资产分布（不含 Long Option）",
            "reporting_currency": "CNY",
            "include_mmf_as_cash": True,
            "include_long_options": False,
        },
        "snapshot": dict(snapshot),
        "portfolio_evidence": evidence_quality,
        "summary": {
            "assignment_count": len(assignment_rows),
            "short_put_count": sum(1 for row in assignment_rows if row["option_type"] == "put"),
            "short_call_count": sum(1 for row in assignment_rows if row["option_type"] == "call"),
            "position_change_count": len(position_changes),
            "warning_count": len(deduped_warnings),
        },
        "cash_coverage": {
            "currency": "CNY",
            "fx_status": "ready" if capacity_fx_complete else "unavailable",
            "available_cash_and_mmf_cny": _money(starting_cash if cash_complete and capacity_fx_complete else None),
            "gross_put_requirement_cny": _money(put_outflow if assignment_cash_complete and capacity_fx_complete else None),
            "call_assignment_inflow_cny": _money(call_inflow if assignment_cash_complete and capacity_fx_complete else None),
            "known_estimated_fees_cny": _money(known_fees) if capacity_fx_complete else None,
            "total_fees_cny": _money(known_fees) if fees_complete and capacity_fx_complete else None,
            "ending_cash_gross_cny": _money(ending_cash_gross) if capacity_fx_complete else None,
            "ending_cash_net_estimated_cny": _money(ending_cash_net) if capacity_fx_complete else None,
            "conservative_put_only_funding_gap_cny": (
                _money(max(_ZERO, -conservative_cash_net))
                if conservative_cash_net is not None and capacity_fx_complete
                else None
            ),
            "terminal_funding_gap_cny": (
                _money(max(_ZERO, -ending_cash_net))
                if ending_cash_net is not None and capacity_fx_complete
                else None
            ),
            "basis": "cross_account_cny_economic_coverage",
            "operational_note": (
                "Longbridge 仅使用可用现金作保守覆盖，不代表完整现金资产；不证明跨账户或跨币种资金可调拨。"
                if any(broker == "长桥" for _, broker in direct_baselines) else
                "仅汇总富途账户的 CNY 经济金额；不证明跨账户或跨币种资金可调拨。"
            ),
        },
        "fee_summary": {
            "status": fee_status,
            "known_estimated_fees_cny": _money(known_fees),
            "total_fees_cny": _money(known_fees) if all_fees_complete else None,
            "missing_fee_count": missing_fee_count,
            "items": fee_items,
        },
        "assignments": assignment_rows,
        "position_changes": position_changes,
        "expiration_ladder": expiry_ladder,
        "distribution": {
            "status": "complete" if complete_values else "partial",
            "gross_assets_cny": _money(gross_assets),
            "liabilities_cny": _money(liabilities),
            "net_assets_cny": _money(net_assets),
            "rows": [{key: value for key, value in row.items() if key != "_value"} for row in distribution_rows],
            "by_category": by_category,
            "by_code": by_code,
            "liabilities": liability_rows,
        },
        "account_breakdown": account_breakdown,
        "fx_facts": sorted(
            fx_facts,
            key=lambda item: (
                _text(item.get("currency")),
                _text(item.get("observed_at")),
                _text(item.get("source")),
            ),
        ),
        "warnings": deduped_warnings,
    }


__all__ = [
    "ASSIGNMENT_SCENARIOS",
    "PORTFOLIO_EVIDENCE_VERSION",
    "SCHEMA_VERSION",
    "project_assignment_scenario",
    "select_assignment_positions",
    "validate_assignment_scenario",
]
