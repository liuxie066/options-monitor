from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
import re
from typing import Any, Callable, Iterable, Mapping, Sequence

from domain.domain.trade_contract_identity import contract_share_quantity, require_option_multiplier
from domain.domain.decision_state_fingerprint import canonical_sha256


SUPPORTED_CASH_CURRENCIES = frozenset({"CNY", "HKD", "USD"})


@dataclass(frozen=True)
class SellPutCashCapacity:
    accepted: bool
    basis: str | None
    reason: str
    cash_required: float | None
    cash_free: float | None
    max_new_contracts: int


@dataclass(frozen=True)
class SellCallShareCapacity:
    accepted: bool
    reason: str
    shares_total: int
    shares_can_sell: int | None
    shares_eligible: int
    shares_locked: int
    shares_available_for_cover: int
    covered_contracts_available: int
    is_fully_covered_available: bool


@dataclass(frozen=True)
class SellPutEffectiveCash:
    available: bool
    native_currency: str
    cash_free: float | None
    reason: str
    skipped_positive_currencies: tuple[str, ...] = ()


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except Exception:
        return None
    try:
        if v != v:
            return None
    except Exception:
        return None
    return v


def _to_nonnegative_int(value: Any) -> int:
    v = _to_float(value)
    if v is None:
        return 0
    return max(0, int(v))


def _normalized_currency_amounts(values: Mapping[str, Any] | None) -> dict[str, float] | None:
    if not isinstance(values, Mapping):
        return None
    normalized: dict[str, float] = {}
    for raw_currency, raw_amount in values.items():
        currency = str(raw_currency or "").strip().upper()
        if currency == "RMB":
            currency = "CNY"
        if not currency:
            continue
        amount = _to_float(raw_amount)
        if amount is None:
            return None
        normalized[currency] = normalized.get(currency, 0.0) + amount
    return normalized


MAX_CROSS_CURRENCY_FX_HAIRCUT_PCT = 0.50


def normalize_cross_currency_fx_haircut_pct(value: Any) -> float:
    """Validate optional cross-currency FX haircut in [0.0, 0.50]; None defaults to 0.0."""
    if value is None or value == "":
        return 0.0
    if isinstance(value, bool):
        raise ValueError("cross_currency_fx_haircut_pct must be numeric within [0.0, 0.50]")
    num = _to_float(value)
    if num is None or num < 0.0 or num > MAX_CROSS_CURRENCY_FX_HAIRCUT_PCT:
        raise ValueError("cross_currency_fx_haircut_pct must be within [0.0, 0.50]")
    return float(num)


def compute_sell_put_effective_cash(
    *,
    cash_by_currency: Mapping[str, Any] | None,
    cash_secured_by_currency: Mapping[str, Any] | None,
    native_currency: str,
    convert_currency: Callable[[float, str, str], float | None],
    cash_required_native: Any = None,
    fx_status: str | None = None,
    cross_currency_fx_haircut_pct: Any = 0.0,
    blocked_currencies: Iterable[str] = (),
) -> SellPutEffectiveCash:
    """Compute assignment capacity in the option's native currency.

    Existing short-put collateral is deducted in its own currency first. The
    candidate's native-currency pool is used at 100%; positive free cash in
    other currencies is used at 100% only when a usable FX observation exists.
    Missing/stale foreign-currency funds are excluded. They block the candidate
    only when the remaining known pool cannot cover one gross assignment.

    When ``blocked_currencies`` is non-empty, strict single-currency isolation
    applies while preserving monotonicity: positive balances in non-native
    currencies are never borrowed, known deficits in blocked currencies fail
    closed immediately, and known deficits in uncontaminated third currencies
    are still deducted via FX (failing closed if FX is unavailable).
    """

    native = str(native_currency or "").strip().upper()
    if native == "RMB":
        native = "CNY"
    if not native:
        return SellPutEffectiveCash(False, "", None, "native_currency_missing")

    blocked_items: list[str] = []
    for raw_blocked in blocked_currencies or ():
        code = str(raw_blocked or "").strip().upper()
        if code == "RMB":
            code = "CNY"
        if not code:
            continue
        if code not in SUPPORTED_CASH_CURRENCIES:
            return SellPutEffectiveCash(False, native, None, "cash_secured_currency_unknown")
        blocked_items.append(code)
    blocked = frozenset(blocked_items)
    if native in blocked:
        return SellPutEffectiveCash(
            False,
            native,
            None,
            f"cash_secured_currency_unavailable:{native}",
        )

    cash = _normalized_currency_amounts(cash_by_currency)
    secured = _normalized_currency_amounts(cash_secured_by_currency or {})
    if cash is None or secured is None:
        return SellPutEffectiveCash(False, native, None, "cash_by_currency_invalid")
    if not cash:
        return SellPutEffectiveCash(False, native, None, "cash_by_currency_missing")

    required = _to_float(cash_required_native)
    if required is not None and required <= 0:
        return SellPutEffectiveCash(False, native, None, "cash_required_invalid")

    try:
        haircut_pct = normalize_cross_currency_fx_haircut_pct(cross_currency_fx_haircut_pct)
    except ValueError:
        return SellPutEffectiveCash(False, native, None, "cross_currency_fx_haircut_invalid")
    total_native = cash.get(native, 0.0) - secured.get(native, 0.0)
    usable_component_count = 1 if native in cash or native in secured else 0
    skipped_positive: list[str] = []
    fx_unavailable_label = (
        "fx_stale"
        if str(fx_status or "").strip().lower() in {"stale", "unavailable_stale"}
        else "fx_unavailable"
    )
    if blocked:
        blocked_tuple = tuple(sorted(blocked))
        blocked_csv = ",".join(blocked_tuple)
        for currency in sorted((set(cash) | set(secured) | set(blocked)) - {native}):
            net_amount = cash.get(currency, 0.0) - secured.get(currency, 0.0)
            if currency in blocked:
                if net_amount < 0:
                    return SellPutEffectiveCash(
                        False,
                        native,
                        None,
                        f"cross_currency_deficit_in_unavailable_currency:{currency}",
                        blocked_tuple,
                    )
                continue
            if net_amount >= 0:
                continue
            converted = convert_currency(net_amount, currency, native)
            converted_value = _to_float(converted)
            if converted_value is None or converted_value >= 0:
                return SellPutEffectiveCash(
                    False,
                    native,
                    None,
                    f"cross_currency_secured_cash_{fx_unavailable_label}:"
                    f"{currency}->{native}",
                    blocked_tuple,
                )
            total_native += converted_value
        if usable_component_count == 0 or (required is not None and total_native < required):
            return SellPutEffectiveCash(
                False,
                native,
                None,
                f"cross_currency_cash_blocked_by_unavailable_currency:{blocked_csv}",
                blocked_tuple,
            )
        return SellPutEffectiveCash(
            True,
            native,
            max(0.0, total_native),
            f"known_cash_only_cross_currency_blocked_by_unavailable_currency:{blocked_csv}",
            blocked_tuple,
        )

    for currency in sorted(set(cash) | set(secured)):
        net_amount = cash.get(currency, 0.0) - secured.get(currency, 0.0)
        if currency == native:
            continue
        if net_amount == 0:
            continue
        converted = convert_currency(net_amount, currency, native)
        converted_value = _to_float(converted)
        if converted_value is None or (
            net_amount > 0 and converted_value <= 0
        ) or (
            net_amount < 0 and converted_value >= 0
        ):
            if net_amount < 0:
                return SellPutEffectiveCash(
                    False,
                    native,
                    None,
                    f"cross_currency_secured_cash_{fx_unavailable_label}:"
                    f"{currency}->{native}",
                )
            skipped_positive.append(currency)
            continue
        usable_component_count += 1
        # Only discount non-native POSITIVE free cash; never shrink negative balances or deficits.
        if net_amount > 0 and haircut_pct > 0.0:
            total_native += converted_value * (1.0 - haircut_pct)
        else:
            total_native += converted_value

    if usable_component_count == 0:
        reason = (
            f"cross_currency_cash_{fx_unavailable_label}:"
            + ",".join(skipped_positive)
            if skipped_positive
            else "cash_capacity_unavailable"
        )
        return SellPutEffectiveCash(False, native, None, reason, tuple(skipped_positive))
    if skipped_positive and required is not None and total_native < required:
        return SellPutEffectiveCash(
            False,
            native,
            None,
            f"cross_currency_cash_{fx_unavailable_label}:"
            + ",".join(skipped_positive),
            tuple(skipped_positive),
        )
    if skipped_positive:
        reason = (
            f"known_cash_only_cross_currency_{fx_unavailable_label}:"
            + ",".join(skipped_positive)
        )
    elif usable_component_count > (1 if native in cash or native in secured else 0):
        reason = "cash_supported_by_same_currency_then_fx"
    else:
        reason = "cash_supported_by_same_currency"
    return SellPutEffectiveCash(
        True,
        native,
        max(0.0, total_native),
        reason,
        tuple(skipped_positive),
    )


def compute_sell_put_cash_capacity(
    *,
    cash_required_native: Any = None,
    cash_free_effective_native: Any = None,
    cash_native_currency: Any = None,
    cash_required_cny: Any = None,
    cash_free_cny: Any = None,
    cash_free_total_cny: Any = None,
    cash_required_usd: Any = None,
    cash_free_usd: Any = None,
    native_basis_prefix: str = "same_currency_then_fx",
) -> SellPutCashCapacity:
    """Decide whether a sell-put candidate has enough known cash headroom."""

    req_native = _to_float(cash_required_native)
    free_native = _to_float(cash_free_effective_native)
    native_currency = str(cash_native_currency or "").strip().upper()
    if req_native is not None and free_native is not None and native_currency:
        accepted = req_native <= free_native
        return SellPutCashCapacity(
            accepted=accepted,
            basis=f"{native_basis_prefix}:{native_currency}",
            reason=("cash_supported" if accepted else "effective_native_cash_insufficient"),
            cash_required=req_native,
            cash_free=free_native,
            max_new_contracts=(max(0, math.floor(free_native / req_native)) if req_native > 0 else 0),
        )

    req_cny = _to_float(cash_required_cny)
    free_cny = _to_float(cash_free_cny)
    free_total_cny = _to_float(cash_free_total_cny)
    req_usd = _to_float(cash_required_usd)
    free_usd = _to_float(cash_free_usd)

    if req_cny is not None and free_cny is not None:
        accepted = req_cny <= free_cny
        return SellPutCashCapacity(
            accepted=accepted,
            basis="base_cny",
            reason=("cash_supported" if accepted else "base_cny_cash_insufficient"),
            cash_required=req_cny,
            cash_free=free_cny,
            max_new_contracts=(max(0, math.floor(free_cny / req_cny)) if req_cny > 0 else 0),
        )

    if req_cny is not None and free_total_cny is not None:
        accepted = req_cny <= free_total_cny
        return SellPutCashCapacity(
            accepted=accepted,
            basis="total_cny",
            reason=("cash_supported" if accepted else "total_cny_cash_insufficient"),
            cash_required=req_cny,
            cash_free=free_total_cny,
            max_new_contracts=(max(0, math.floor(free_total_cny / req_cny)) if req_cny > 0 else 0),
        )

    if req_usd is not None and free_usd is not None:
        accepted = req_usd <= free_usd
        return SellPutCashCapacity(
            accepted=accepted,
            basis="usd",
            reason=("cash_supported" if accepted else "usd_cash_insufficient"),
            cash_required=req_usd,
            cash_free=free_usd,
            max_new_contracts=(max(0, math.floor(free_usd / req_usd)) if req_usd > 0 else 0),
        )

    return SellPutCashCapacity(
        accepted=False,
        basis=None,
        reason="cash_basis_missing",
        cash_required=None,
        cash_free=None,
        max_new_contracts=0,
    )


def compute_sell_call_share_capacity(
    *,
    shares_total: Any,
    shares_can_sell: Any = None,
    shares_locked: Any = 0,
    multiplier: Any,
    shares_available_for_cover: Any = None,
) -> SellCallShareCapacity:
    """Compute account share capacity for CC candidates."""

    total_value = _to_float(shares_total)
    total = _to_nonnegative_int(shares_total)
    can_sell_value = _to_float(shares_can_sell)
    can_sell = (
        _to_nonnegative_int(shares_can_sell)
        if can_sell_value is not None
        else None
    )
    locked = _to_nonnegative_int(shares_locked)
    explicit_available = _to_float(shares_available_for_cover)
    eligible = min(total, can_sell) if can_sell is not None else total
    available = eligible - locked

    def _result(reason: str) -> SellCallShareCapacity:
        return SellCallShareCapacity(
            accepted=False,
            reason=reason,
            shares_total=total,
            shares_can_sell=can_sell,
            shares_eligible=eligible,
            shares_locked=locked,
            shares_available_for_cover=max(0, available),
            covered_contracts_available=0,
            is_fully_covered_available=False,
        )

    if total_value is None or total_value < 0:
        return _result("shares_total_invalid")
    if can_sell_value is None or can_sell_value < 0:
        return _result("can_sell_qty_missing_or_invalid")
    if locked > eligible:
        return _result("locked_shares_exceed_eligible_underlying")
    if explicit_available is not None and (
        explicit_available < 0
        or float(int(explicit_available)) != explicit_available
        or int(explicit_available) != available
    ):
        return _result("share_capacity_facts_inconsistent")

    try:
        multiplier_int = require_option_multiplier(multiplier)
    except (TypeError, ValueError):
        return _result("invalid_multiplier")

    covered_contracts = max(0, available) // multiplier_int
    accepted = covered_contracts >= 1
    return SellCallShareCapacity(
        accepted=accepted,
        reason=("share_capacity_supported" if accepted else "share_capacity_insufficient"),
        shares_total=total,
        shares_can_sell=can_sell,
        shares_eligible=eligible,
        shares_locked=locked,
        shares_available_for_cover=available,
        covered_contracts_available=covered_contracts,
        is_fully_covered_available=accepted,
    )


def compute_short_call_locked_shares(
    *,
    contracts_open: Any,
    multiplier: Any = None,
    underlying_share_locked: Any = None,
    contracts_total: Any = None,
) -> int | None:
    locked = _to_float(underlying_share_locked)
    open_contracts = _to_nonnegative_int(contracts_open)
    total_contracts = _to_nonnegative_int(contracts_total)

    if open_contracts <= 0:
        return 0

    if locked is not None:
        if total_contracts > 0 and open_contracts < total_contracts:
            locked = float(locked) / float(total_contracts) * float(open_contracts)
        return max(0, int(locked))

    try:
        return contract_share_quantity(open_contracts, multiplier)
    except (TypeError, ValueError):
        return None


def _share_coverage_contract_value(
    fields: Mapping[str, Any],
    contract_key: Mapping[str, Any],
    nested_key: str,
    *flat_keys: str,
) -> Any:
    """Prefer nested contract identity, falling back only for None or empty strings."""
    nested = contract_key.get(nested_key)
    if nested not in (None, ""):
        return nested
    for flat_key in flat_keys:
        flat = fields.get(flat_key)
        if flat not in (None, ""):
            return flat
    return None


def _current_short_call_locked_shares(
    position_lots: list[Mapping[str, Any]],
    *,
    account: str,
    symbol: str,
) -> int | None:
    """Sum matching open Short Call locks, stopping at the first missing basis."""
    locked = 0
    for raw in position_lots:
        fields = raw.get("fields") if isinstance(raw.get("fields"), Mapping) else raw
        contract_key = fields.get("contract_key")
        contract_key = contract_key if isinstance(contract_key, Mapping) else {}

        if (
            str(
                _share_coverage_contract_value(fields, contract_key, "account", "account") or ""
            ).strip().lower()
            != account
            or str(
                _share_coverage_contract_value(fields, contract_key, "underlying_symbol", "symbol") or ""
            ).strip().upper()
            != symbol
            or str(
                _share_coverage_contract_value(fields, contract_key, "option_type", "option_type") or ""
            ).strip().lower()
            != "call"
            or str(
                fields.get("position_side")
                or fields.get("side")
                or ""
            ).strip().lower()
            != "short"
            or str(fields.get("status") or "").strip().lower() == "close"
        ):
            continue
        shares = compute_short_call_locked_shares(
            contracts_open=fields.get("contracts_open", fields.get("contracts_opened")),
            contracts_total=fields.get("contracts_opened") or fields.get("contracts"),
            multiplier=fields.get("multiplier"),
            underlying_share_locked=fields.get("underlying_share_locked"),
        )
        if shares is None:
            return None
        locked += shares
    return locked


def _current_wheel_reserved_shares(
    wheel_batches: list[Mapping[str, Any]],
    *,
    account: str,
    symbol: str,
) -> int:
    """Sum reservations from active batches in the normalized account/symbol scope."""
    return sum(
        contract_share_quantity(batch.get("active_intent_reserved_shares", 0), 1)
        for batch in wheel_batches
        if str(batch.get("account") or "").strip().lower() == account
        and str(batch.get("symbol") or "").strip().upper() == symbol
        and str(batch.get("lifecycle_status") or "") == "active"
    )


def _prior_share_coverage_basis(fact: Mapping[str, Any]) -> tuple[int, int, int]:
    """Read prior usage before eligible shares, reconstructing legacy facts when absent."""
    prior_locked = int(fact.get("shares_locked") or 0)
    prior_reserved = int(fact.get("shares_reserved") or 0)
    eligible = int(
        fact.get("shares_eligible")
        if fact.get("shares_eligible") is not None
        else int(fact.get("shares_available_for_cover"))
        + prior_locked
        + prior_reserved
    )
    return prior_locked, prior_reserved, eligible


def _refreshed_share_coverage_fact(
    fact: Mapping[str, Any],
    *,
    account: str,
    symbol: str,
    locked: int,
    reserved: int,
) -> dict[str, Any]:
    """Apply current usage to the prior fact and update identity only when usage changes."""
    try:
        prior_locked, prior_reserved, eligible = _prior_share_coverage_basis(fact)
    except (TypeError, ValueError):
        return {**fact, "status": "unavailable", "reason": "shares_eligible_invalid"}
    status = "available" if min(eligible, locked, reserved) >= 0 else "unavailable"
    if locked + reserved > eligible:
        status = "unavailable"
    reason = None if status == "available" else "share_capacity_oversubscribed"
    identity = str(fact.get("capacity_identity_hash") or "").strip()
    if (
        prior_locked != locked
        or prior_reserved != reserved
    ):
        identity = canonical_sha256(
            {
                "prior_capacity_identity_hash": identity,
                "account": account,
                "symbol": symbol,
                "shares_eligible": eligible,
                "shares_locked": locked,
                "shares_reserved": reserved,
            }
        )
    return {
        **fact,
        "status": status,
        "reason": reason,
        "shares_locked": locked,
        "shares_reserved": reserved,
        "shares_available_for_cover": max(0, eligible - locked - reserved),
        "capacity_identity_hash": identity,
    }


def revalidate_opening_share_coverage(
    coverage_fact: Mapping[str, Any],
    position_lots: list[Mapping[str, Any]],
    wheel_batches: list[Mapping[str, Any]],
    *,
    account: str,
    symbol: str,
) -> dict[str, Any]:
    """Refresh ledger-owned coverage inside the caller's current transaction."""

    account_value = str(account or "").strip().lower()
    symbol_value = str(symbol or "").strip().upper()
    fact = dict(coverage_fact or {})
    if (
        str(fact.get("account") or "").strip().lower() != account_value
        or str(fact.get("symbol") or "").strip().upper() != symbol_value
        or str(fact.get("status") or "").strip().lower() != "available"
    ):
        return {**fact, "status": "unavailable", "reason": "coverage_fact_invalid"}
    locked = _current_short_call_locked_shares(
        position_lots, account=account_value, symbol=symbol_value,
    )
    if locked is None:
        return {
            **fact,
            "status": "unavailable",
            "reason": "short_call_locked_shares_basis_missing",
        }
    try:
        reserved = _current_wheel_reserved_shares(
            wheel_batches, account=account_value, symbol=symbol_value,
        )
    except ValueError:
        return {**fact, "status": "unavailable", "reason": "wheel_intent_reserved_shares_invalid"}
    return _refreshed_share_coverage_fact(
        fact, account=account_value, symbol=symbol_value, locked=locked, reserved=reserved,
    )


def compute_short_put_cash_secured(
    *,
    contracts_open: Any,
    contracts_total: Any = None,
    cash_secured_amount: Any = None,
    strike: Any = None,
    multiplier: Any = None,
) -> float | None:
    open_contracts = _to_nonnegative_int(contracts_open)
    total_contracts = _to_nonnegative_int(contracts_total)
    cash_secured = _to_float(cash_secured_amount)

    if open_contracts <= 0:
        return 0.0

    if cash_secured is None:
        strike_v = _to_float(strike)
        if strike_v is None:
            return None
        basis_contracts = total_contracts if total_contracts > 0 else open_contracts
        try:
            cash_secured = strike_v * contract_share_quantity(basis_contracts, multiplier)
        except (TypeError, ValueError):
            return None

    if total_contracts > 0 and open_contracts < total_contracts:
        cash_secured = float(cash_secured) / float(total_contracts) * float(open_contracts)
    return max(0.0, float(cash_secured))


def _opening_share_capacity_order(rows: list[dict[str, Any]]) -> list[int]:
    return sorted(
        range(len(rows)),
        key=lambda index: (
            0
            if str(rows[index].get("strategy_family") or "").lower() == "wheel"
            else 1,
            _to_float(rows[index].get("assignment_at_ms")) or 0.0,
            str(rows[index].get("stock_lot_id") or ""),
            index,
        ),
    )


def allocate_opening_share_capacity(
    coverage_facts: list[dict[str, Any]],
    claims: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Allocate one shared stock pool to Wheel first, then ordinary CC."""

    facts: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in coverage_facts:
        account = str(raw.get("account") or "").strip().lower()
        symbol = str(raw.get("symbol") or "").strip().upper()
        if not account or not symbol:
            continue
        key = (account, symbol)
        facts[key] = dict(raw) if key not in facts else {"status": "unavailable"}

    def _positive_exact_int(value: Any) -> int:
        if isinstance(value, bool):
            return 0
        number = _to_float(value)
        if number is None or number <= 0 or not number.is_integer():
            return 0
        return int(number)

    prepared: list[dict[str, Any]] = []
    claim_indexes: dict[str, list[int]] = {}
    invalid_indexes: set[int] = set()
    for index, raw in enumerate(claims):
        row = dict(raw)
        account = str(row.get("account") or "").strip().lower()
        symbol = str(row.get("symbol") or "").strip().upper()
        claim_id = str(row.get("claim_id") or "").strip()
        try:
            multiplier = require_option_multiplier(row.get("multiplier"))
        except (TypeError, ValueError):
            multiplier = 0
        requested = _positive_exact_int(row.get("requested_contracts"))
        if not account or not symbol or not claim_id or not multiplier or not requested:
            invalid_indexes.add(index)
        claim_indexes.setdefault(claim_id, []).append(index)
        prepared.append(
            {
                "row": row,
                "key": (account, symbol),
                "multiplier": multiplier,
                "requested": requested,
            }
        )
    for claim_id, indexes in claim_indexes.items():
        if not claim_id or len(indexes) > 1:
            invalid_indexes.update(indexes)
    invalid_pools = {
        prepared[index]["key"]
        for index in invalid_indexes
        if all(prepared[index]["key"])
    }

    remaining: dict[tuple[str, str], int] = {}
    out_by_index: dict[int, dict[str, Any]] = {}
    for index in _opening_share_capacity_order(
        [dict(item["row"]) for item in prepared]
    ):
        prepared_claim = prepared[index]
        row = dict(prepared_claim["row"])
        key = prepared_claim["key"]
        fact = facts.get(key)
        multiplier = int(prepared_claim["multiplier"])
        requested = int(prepared_claim["requested"])
        result = {
            **row,
            "requested_contracts": max(0, requested),
            "requested_shares": contract_share_quantity(requested, multiplier) if multiplier > 0 else 0,
            "granted_contracts": 0,
            "granted_shares": 0,
            "capacity_before": None,
            "capacity_after": None,
            "allocation_status": "blocked",
            "allocation_reason": "share_capacity_fact_unavailable",
        }
        if index in invalid_indexes:
            result["allocation_reason"] = "share_capacity_claim_invalid"
            out_by_index[index] = result
            continue
        if key in invalid_pools:
            result["allocation_reason"] = "share_capacity_pool_invalid"
            out_by_index[index] = result
            continue
        if (
            not isinstance(fact, Mapping)
            or str(fact.get("status") or "").lower() != "available"
        ):
            out_by_index[index] = result
            continue
        if key not in remaining:
            try:
                eligible = int(fact.get("shares_eligible"))
                occupied = int(fact.get("shares_locked"))
                reserved = int(fact.get("shares_reserved"))
            except (TypeError, ValueError):
                result["allocation_reason"] = "share_capacity_fact_invalid"
                out_by_index[index] = result
                continue
            if min(eligible, occupied, reserved) < 0 or occupied + reserved > eligible:
                result["allocation_reason"] = "share_capacity_oversubscribed"
                result["risk_level"] = "high"
                out_by_index[index] = result
                remaining[key] = 0
                continue
            remaining[key] = eligible - occupied - reserved
        before = remaining[key]
        granted = min(requested, before // multiplier)
        after = before - contract_share_quantity(granted, multiplier)
        remaining[key] = after
        result.update(
            granted_contracts=granted,
            granted_shares=contract_share_quantity(granted, multiplier),
            capacity_before=before,
            capacity_after=after,
            allocation_status=("allocated" if granted else "blocked"),
            allocation_reason=(
                "share_capacity_supported"
                if granted == requested
                else "share_capacity_partially_supported"
                if granted
                else "share_capacity_insufficient"
            ),
        )
        out_by_index[index] = result
    return [out_by_index[index] for index in range(len(claims))]


def withdraw_opening_share_capacity_grants(
    allocations: list[dict[str, Any]],
    rejected_claim_ids: set[str],
) -> list[dict[str, Any]]:
    """Withdraw rejected grants without reallocating their released capacity."""
    rows = [dict(item) for item in allocations]
    rejected = {str(item or "").strip() for item in rejected_claim_ids if str(item or "").strip()}
    affected_pools = {
        (
            str(row.get("account") or "").strip().lower(),
            str(row.get("symbol") or "").strip().upper(),
        )
        for row in rows
        if str(row.get("claim_id") or "").strip() in rejected
        and int(row.get("granted_contracts") or 0) > 0
    }
    remaining: dict[tuple[str, str], int] = {}
    for index in _opening_share_capacity_order(rows):
        row = rows[index]
        pool = (
            str(row.get("account") or "").strip().lower(),
            str(row.get("symbol") or "").strip().upper(),
        )
        if pool not in affected_pools or row.get("capacity_before") is None:
            continue
        before = remaining.setdefault(pool, int(row["capacity_before"]))
        claim_id = str(row.get("claim_id") or "").strip()
        granted = 0 if claim_id in rejected else int(row.get("granted_contracts") or 0)
        multiplier = require_option_multiplier(row.get("multiplier"))
        granted_shares = contract_share_quantity(granted, multiplier)
        after = before - granted_shares
        if min(before, granted, multiplier, granted_shares, after) < 0:
            raise ValueError("opening share capacity withdrawal is invalid")
        row.update(
            granted_contracts=granted,
            granted_shares=granted_shares,
            capacity_before=before,
            capacity_after=after,
        )
        if claim_id in rejected:
            row.update(
                allocation_status="blocked",
                allocation_reason="wheel_capacity_grant_candidate_rejected",
            )
        remaining[pool] = after
    return rows


def _cash_claim_reservation(
    raw: Mapping[str, Any],
) -> tuple[str, float] | None:
    currency = str(
        raw.get("currency")
        or raw.get("cash_reservation_currency")
        or raw.get("cash_native_currency")
        or ""
    ).strip().upper()
    if currency == "RMB":
        currency = "CNY"
    amount = _to_float(
        raw.get("cash_reservation_amount")
        or raw.get("reserved_cash_amount")
    )
    if amount is None:
        strike = _to_float(raw.get("strike"))
        multiplier = raw.get("multiplier")
        contracts = _to_float(
            raw.get("requested_contracts")
            or raw.get("granted_contracts")
            or raw.get("contracts")
            or 1
        )
        if strike is not None and contracts is not None:
            try:
                amount = float(strike) * contract_share_quantity(contracts, multiplier)
            except (TypeError, ValueError):
                return None
    if not currency or amount is None or amount <= 0:
        return None
    return currency, amount


@dataclass(frozen=True)
class _WheelPutCashFacts:
    raw: Mapping[str, Any]
    account: str
    authority: Mapping[str, Any]
    cash: dict[str, float] | None
    existing_secured: dict[str, float] | None
    fx_snapshot: Any
    available: bool
    status: str = "unavailable"
    blocked_currencies: frozenset[str] = frozenset()


def _normalize_wheel_put_cash_facts(fact: Mapping[str, Any]) -> _WheelPutCashFacts:
    """Normalize physical cash facts once, before copying or hashing claims."""
    account = str(fact.get("account") or "").strip().lower()
    authority = fact.get("cash_authority")
    authority = dict(authority) if isinstance(authority, Mapping) else {}
    cash = _normalized_currency_amounts(fact.get("cash_by_currency"))
    existing_secured = _normalized_currency_amounts(
        fact.get("cash_secured_by_currency") or {}
    )
    fx_snapshot = fact.get("fx_snapshot")
    raw_status = str(fact.get("status") or "").strip().lower()
    raw_blocked = fact.get("blocked_currencies")
    blocked_valid = True
    blocked_set: set[str] = set()
    if raw_blocked is None:
        pass
    elif isinstance(raw_blocked, (list, tuple, set, frozenset)):
        for raw_item in raw_blocked:
            if not isinstance(raw_item, str):
                blocked_valid = False
                break
            ccy = raw_item.strip().upper()
            if ccy == "RMB":
                ccy = "CNY"
            if not ccy or ccy not in SUPPORTED_CASH_CURRENCIES:
                blocked_valid = False
                break
            blocked_set.add(ccy)
    else:
        blocked_valid = False
    blocked_currencies = frozenset(blocked_set)
    status_ok = (
        (raw_status == "available" and not blocked_currencies)
        or (raw_status == "partial" and bool(blocked_currencies) and blocked_valid)
    )
    fact_available = (
        bool(account)
        and status_ok
        and blocked_valid
        and str(authority.get("status") or "").strip().lower() == "available"
        and bool(str(fact.get("cash_authority_hash") or "").strip())
        and cash is not None
        and bool(cash)
        and existing_secured is not None
        and isinstance(fx_snapshot, Mapping)
    )
    return _WheelPutCashFacts(
        raw=fact,
        account=account,
        authority=authority,
        cash=cash,
        existing_secured=existing_secured,
        fx_snapshot=fx_snapshot,
        available=fact_available,
        status=raw_status if fact_available else "unavailable",
        blocked_currencies=blocked_currencies if fact_available else frozenset(),
    )


def _wheel_put_cash_identity_hashes(
    facts: _WheelPutCashFacts,
    ordinary_rows: list[dict[str, Any]],
    intent_rows: list[dict[str, Any]],
    wheel_rows: list[dict[str, Any]],
) -> tuple[str, str]:
    """Hash the capacity facts and then the claims, independently of input order."""
    ordinary_identity_rows = sorted(ordinary_rows, key=canonical_sha256)
    intent_identity_rows = sorted(intent_rows, key=canonical_sha256)
    wheel_identity_rows = sorted(wheel_rows, key=canonical_sha256)
    capacity_identity_payload: dict[str, Any] = {
        "schema_version": "wheel_put_cash_capacity.v1",
        "account": facts.account,
        "cash_authority": facts.authority,
        "cash_authority_hash": facts.raw.get("cash_authority_hash"),
        "cash_capacity_fact_identity_hash": facts.raw.get("capacity_identity_hash"),
        "cash_by_currency": facts.cash,
        "cash_secured_by_currency": facts.existing_secured,
        "ordinary_put_claims": ordinary_identity_rows,
        "active_wheel_put_intents": intent_identity_rows,
        "fx_snapshot": dict(facts.fx_snapshot) if isinstance(facts.fx_snapshot, Mapping) else None,
    }
    if facts.blocked_currencies:
        capacity_identity_payload["blocked_currencies"] = sorted(facts.blocked_currencies)
    capacity_identity_hash = canonical_sha256(capacity_identity_payload)
    allocation_input_hash = canonical_sha256(
        {
            "capacity_identity_hash": capacity_identity_hash,
            "wheel_put_claims": wheel_identity_rows,
        }
    )
    return capacity_identity_hash, allocation_input_hash


def _wheel_put_prior_cash_reservations(
    facts: _WheelPutCashFacts,
    ordinary_rows: list[dict[str, Any]],
    intent_rows: list[dict[str, Any]],
) -> tuple[dict[str, float], bool]:
    """Accumulate valid prior claims even when another prior claim is invalid."""
    secured = dict(facts.existing_secured or {})
    prior_invalid = False
    for row in [*ordinary_rows, *intent_rows]:
        reservation = _cash_claim_reservation(row)
        if (
            reservation is None
            or str(row.get("account") or facts.account).strip().lower() != facts.account
        ):
            prior_invalid = True
            continue
        currency, amount = reservation
        secured[currency] = secured.get(currency, 0.0) + amount

    return secured, prior_invalid


def _wheel_put_duplicate_claim_indexes(wheel_rows: list[dict[str, Any]]) -> set[int]:
    """Reject every occurrence of a duplicate or blank normalized claim ID."""
    claim_indexes: dict[str, list[int]] = {}
    for index, row in enumerate(wheel_rows):
        claim_indexes.setdefault(str(row.get("claim_id") or "").strip(), []).append(
            index
        )
    return {
        index
        for claim_id, indexes in claim_indexes.items()
        if not claim_id or len(indexes) != 1
        for index in indexes
    }


def _grant_wheel_put_cash_claim(
    result: dict[str, Any],
    *,
    facts: _WheelPutCashFacts,
    reservation: tuple[str, float],
    requested: int,
    secured: dict[str, float],
    convert_currency: Callable[[float, str, str], float | None],
    accept_grant: Callable[[Mapping[str, Any]], bool] | None,
) -> None:
    """Offer a grant on the output row; reserve unrounded cash only if accepted."""
    currency, unit_required = reservation
    effective = compute_sell_put_effective_cash(
        cash_by_currency=facts.cash,
        cash_secured_by_currency=secured,
        native_currency=currency,
        convert_currency=convert_currency,
        cash_required_native=unit_required,
        fx_status=str(facts.raw.get("fx_status") or ""),
        cross_currency_fx_haircut_pct=facts.raw.get("cross_currency_fx_haircut_pct", 0.0),
        blocked_currencies=facts.blocked_currencies,
    )
    if not effective.available or effective.cash_free is None:
        result["allocation_reason"] = effective.reason
        return
    capacity = compute_sell_put_cash_capacity(
        cash_required_native=unit_required,
        cash_free_effective_native=effective.cash_free,
        cash_native_currency=currency,
    )
    granted = min(requested, capacity.max_new_contracts)
    reserved_amount = unit_required * granted
    before = float(effective.cash_free)
    after = max(0.0, before - reserved_amount)
    result.update(
        granted_contracts=granted,
        cash_reservation_amount=round(reserved_amount, 6),
        capacity_before=round(before, 6),
        capacity_after=round(after, 6),
        allocation_status="allocated" if granted else "blocked",
        allocation_reason=(
            "cash_capacity_supported"
            if granted == requested
            else "cash_capacity_partially_supported"
            if granted
            else "effective_native_cash_insufficient"
        ),
    )
    if granted and accept_grant is not None and not accept_grant(result):
        result.update(
            granted_contracts=0,
            cash_reservation_amount=0.0,
            capacity_after=round(before, 6),
            allocation_status="blocked",
            allocation_reason="wheel_capacity_grant_candidate_rejected",
        )
    elif granted:
        secured[currency] = secured.get(currency, 0.0) + reserved_amount


def _allocate_wheel_put_cash_claim(
    row: dict[str, Any],
    *,
    facts: _WheelPutCashFacts,
    identity_hashes: tuple[str, str],
    invalid_identity: bool,
    prior_invalid: bool,
    secured: dict[str, float],
    convert_currency: Callable[[float, str, str], float | None],
    accept_grant: Callable[[Mapping[str, Any]], bool] | None,
) -> dict[str, Any]:
    """Apply claim gates in their established reason precedence, then offer cash."""
    capacity_identity_hash, allocation_input_hash = identity_hashes
    reservation = _cash_claim_reservation(
        {**row, "requested_contracts": 1}
    )
    try:
        requested = _to_nonnegative_int(row.get("requested_contracts"))
    except (TypeError, ValueError):
        requested = 0
    result = {
        **row,
        "capacity_identity_hash": capacity_identity_hash,
        "allocation_input_hash": allocation_input_hash,
        "requested_contracts": requested,
        "granted_contracts": 0,
        "cash_reservation_amount": 0.0,
        "cash_reservation_currency": reservation[0] if reservation else None,
        "capacity_before": None,
        "capacity_after": None,
        "allocation_status": "blocked",
        "allocation_reason": "cash_capacity_fact_unavailable",
    }
    if invalid_identity or reservation is None or requested <= 0:
        result["allocation_reason"] = "cash_capacity_claim_invalid"
    elif str(row.get("account") or "").strip().lower() != facts.account:
        result["allocation_reason"] = "cash_capacity_claim_account_mismatch"
    elif not facts.available:
        pass
    elif prior_invalid:
        result["allocation_reason"] = "prior_cash_claim_invalid"
    else:
        _grant_wheel_put_cash_claim(
            result,
            facts=facts,
            reservation=reservation,
            requested=requested,
            secured=secured,
            convert_currency=convert_currency,
            accept_grant=accept_grant,
        )
    return result


def allocate_wheel_put_cash_capacity(
    *,
    cash_capacity_fact: Mapping[str, Any],
    ordinary_put_claims: Sequence[Mapping[str, Any]],
    active_wheel_put_intents: Sequence[Mapping[str, Any]],
    wheel_put_claims: Sequence[Mapping[str, Any]],
    convert_currency: Callable[[float, str, str], float | None],
    accept_grant: Callable[[Mapping[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Grant claims in order, reserving cash only after optional candidate acceptance."""

    fact = dict(cash_capacity_fact or {})
    facts = _normalize_wheel_put_cash_facts(fact)
    ordinary_rows = [dict(item) for item in ordinary_put_claims]
    intent_rows = [dict(item) for item in active_wheel_put_intents]
    wheel_rows = [dict(item) for item in wheel_put_claims]
    identity_hashes = _wheel_put_cash_identity_hashes(
        facts, ordinary_rows, intent_rows, wheel_rows,
    )
    capacity_identity_hash, allocation_input_hash = identity_hashes
    secured, prior_invalid = _wheel_put_prior_cash_reservations(facts, ordinary_rows, intent_rows)
    duplicate_indexes = _wheel_put_duplicate_claim_indexes(wheel_rows)
    allocations_by_index: dict[int, dict[str, Any]] = {}
    order = sorted(
        range(len(wheel_rows)),
        key=lambda index: (
            _to_float(wheel_rows[index].get("assignment_at_ms")) or 0.0,
            str(wheel_rows[index].get("wheel_branch_id") or ""),
            str(wheel_rows[index].get("claim_id") or ""),
            index,
        ),
    )
    for index in order:
        allocations_by_index[index] = _allocate_wheel_put_cash_claim(
            wheel_rows[index],
            facts=facts,
            identity_hashes=identity_hashes,
            invalid_identity=index in duplicate_indexes,
            prior_invalid=prior_invalid,
            secured=secured,
            convert_currency=convert_currency,
            accept_grant=accept_grant,
        )
    allocations = [allocations_by_index[index] for index in range(len(wheel_rows))]
    return {
        "account": facts.account,
        "status": (
            "partial"
            if facts.available and not prior_invalid and facts.blocked_currencies
            else ("available" if facts.available and not prior_invalid else "unavailable")
        ),
        "capacity_identity_hash": capacity_identity_hash,
        "allocation_input_hash": allocation_input_hash,
        "allocations": allocations,
        "cash_secured_after_by_currency": dict(sorted(secured.items())),
    }


def allocate_portfolio_capacity_shadow(ranked_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Greedily allocate existing ranked candidates without changing their rank."""

    scoped_rows = [
        {**row, "_capacity_scope": _capacity_scope(row)}
        for row in ranked_rows
    ]
    cash_pools = _consistent_pools(
        scoped_rows,
        key_fields=("account", "_capacity_scope"),
        value_fields=("cash_free_cny", "cash_free_total_cny"),
    )
    share_pools = _consistent_pools(
        scoped_rows,
        key_fields=("account", "_capacity_scope", "symbol"),
        value_fields=("shares_available_for_cover",),
    )
    selected_groups: set[tuple[str, str, str, str]] = set()
    out: list[dict[str, Any]] = []
    for rank, source in enumerate(ranked_rows, start=1):
        row = dict(source)
        account = str(row.get("account") or "").strip().lower()
        symbol = str(row.get("symbol") or "").strip().upper()
        capacity_scope = _capacity_scope(row)
        family = _strategy_family(row)
        group = (account, capacity_scope, symbol, family)
        result = {
            **row,
            "allocation_rank": rank,
            "strategy_family": family,
            "allocation_status": "not_evaluable",
            "allocation_reason": "strategy_family_missing",
            "allocated_contracts": 0,
            "capacity_before": None,
            "capacity_required": None,
            "capacity_after": None,
            "capacity_unit": None,
        }
        if not account or not symbol or family not in {"sell_put", "covered_call"}:
            out.append(result)
            continue
        if group in selected_groups:
            result.update(
                allocation_status="alternative_not_allocated",
                allocation_reason="primary_candidate_already_allocated",
            )
            out.append(result)
            continue

        contracts = max(1, _to_nonnegative_int(row.get("contracts") or row.get("contract_count") or 1))
        if family == "sell_put":
            pool_key = (account, capacity_scope)
            pool = cash_pools.get(pool_key)
            required = _to_float(row.get("cash_required_cny") or row.get("assignment_notional_cny"))
            unit = "CNY"
        else:
            pool_key = (account, capacity_scope, symbol.lower())
            pool = share_pools.get(pool_key)
            multiplier = row.get("multiplier")
            try:
                required = contract_share_quantity(contracts, multiplier)
            except (TypeError, ValueError):
                required = None
            unit = "shares"
        result.update(capacity_before=pool, capacity_required=required, capacity_unit=unit)
        if pool is None:
            result["allocation_reason"] = "capacity_pool_missing_or_inconsistent"
        elif required is None or required <= 0:
            result["allocation_reason"] = "candidate_capacity_requirement_missing"
        elif required > pool:
            result.update(
                allocation_status="capacity_blocked",
                allocation_reason="portfolio_capacity_insufficient",
                capacity_after=pool,
            )
        else:
            remaining = max(0.0, pool - required)
            if family == "sell_put":
                cash_pools[pool_key] = remaining
            else:
                share_pools[pool_key] = remaining
            selected_groups.add(group)
            result.update(
                allocation_status="allocated",
                allocation_reason="portfolio_capacity_supported",
                allocated_contracts=contracts,
                capacity_after=remaining,
            )
        out.append(result)
    return out


def _strategy_family(row: dict[str, Any]) -> str:
    value = str(row.get("strategy_family") or "").strip().lower()
    if value in {"sell_put", "covered_call"}:
        return value
    option_type = str(row.get("option_type") or row.get("mode") or "").strip().lower()
    return "sell_put" if option_type == "put" else "covered_call" if option_type == "call" else ""


def _capacity_scope(row: Mapping[str, Any]) -> str:
    return str(
        row.get("capacity_identity_hash")
        or row.get("futu_account_id")
        or row.get("account")
        or ""
    ).strip().lower()


def _consistent_pools(
    rows: list[dict[str, Any]],
    *,
    key_fields: tuple[str, ...],
    value_fields: tuple[str, ...],
) -> dict[tuple[str, ...], float | None]:
    values: dict[tuple[str, ...], list[float]] = {}
    for row in rows:
        key = tuple(str(row.get(field) or "").strip().lower() for field in key_fields)
        if not all(key):
            continue
        value = next(
            (
                parsed
                for field in value_fields
                if (parsed := _to_float(row.get(field))) is not None
            ),
            None,
        )
        if value is not None and value >= 0:
            values.setdefault(key, []).append(value)
    out: dict[tuple[str, ...], float | None] = {}
    for key, items in values.items():
        first = items[0]
        out[key] = first if all(abs(item - first) <= 1e-6 for item in items[1:]) else None
    return out


def broker_capacity_binding(context: Mapping[str, Any]) -> dict[str, Any]:
    """Read explicit broker identity; retain the existing OpenD v1 representation."""
    authority = context.get("capacity_authority")
    if not isinstance(authority, Mapping):
        return {}
    provider = context.get("portfolio_source_name")
    if provider == "futu" and authority.get("source") == "opend":
        return {"broker_id": "futu", "broker_account_id": authority.get("futu_account_id"),
                **{key: authority.get(key) for key in ("logical_account", "trd_env", "market", "status")}}
    if (provider == "longbridge" and authority.get("source") == "longbridge"
            and authority.get("schema_version") == "physical_account_capacity_authority.v2"
            and authority.get("broker_id") == "longbridge"
            and authority.get("binding_method") == "user_confirmed_credentials_sha256"
            and authority.get("broker_echoed") is False
            and isinstance(authority.get("credential_binding_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", authority["credential_binding_sha256"])):
        return {key: authority.get(key) for key in
                ("broker_id", "broker_account_id", "logical_account", "trd_env", "market", "status",
                 "credential_binding_sha256", "binding_method", "broker_echoed")}
    return {}


def evaluate_cash_snapshot(
    context: Mapping[str, Any], *, expected_authority: Mapping[str, Any],
    evaluated_at: datetime, max_age_sec: Any,
) -> dict[str, Any]:
    """Evaluate cash evidence only; clocks, config and I/O belong to the caller."""
    reasons: set[str] = set()
    expected_broker = expected_authority.get("broker_id", "futu")
    if context.get("portfolio_source_name") != expected_broker:
        reasons.add("CASH_SOURCE_INVALID")
    authority = broker_capacity_binding(context)
    expected = {**expected_authority, "broker_id": expected_broker,
                "broker_account_id": expected_authority.get("broker_account_id") if expected_broker != "futu" else expected_authority.get("futu_account_id")}
    fields = ("logical_account", "broker_id", "broker_account_id", "trd_env", "market")
    if expected_broker == "longbridge":
        fields += ("credential_binding_sha256",)
    if (authority.get("status") != "available"
            or expected_authority.get("trd_env") not in {"REAL", "SIMULATE"}
            or expected_authority.get("market") not in {"us", "hk"}
            or any(not expected.get(key) or authority.get(key) != expected[key]
                   for key in fields)):
        reasons.add("CASH_IDENTITY_MISMATCH")
    filters = context.get("filters")
    if (not isinstance(filters, Mapping)
            or filters.get("account") != expected_authority.get("logical_account")
            or context.get("source_account_identifiers") != [expected["broker_account_id"]]):
        reasons.add("CASH_IDENTITY_MISMATCH")
    amounts = context.get("cash_by_currency")
    if not isinstance(amounts, Mapping) or not amounts:
        reasons.add("CASH_AMOUNT_INVALID")
    else:
        for currency, raw in amounts.items():
            value = _to_float(raw)
            if (not isinstance(currency, str) or len(currency) != 3
                    or not currency.isascii() or not currency.isalpha() or currency != currency.upper()
                    or value is None or not math.isfinite(value)):
                reasons.add("CASH_AMOUNT_INVALID")
            elif currency not in SUPPORTED_CASH_CURRENCIES:
                reasons.add("CASH_CURRENCY_UNSUPPORTED")
    errors = context.get("cash_balance_unavailable_by_row")
    if context.get("cash_balance_reliable") is not True or not isinstance(errors, Mapping) or errors:
        reasons.add("CASH_BALANCE_UNRELIABLE")
    source_status = context.get("cash_source_observation_status", context.get("source_observation_status"))
    if source_status == "stale":
        reasons.add("CASH_OBSERVATION_STALE")
    elif source_status not in (None, "trusted"):
        reasons.add("CASH_BALANCE_UNRELIABLE")
    if context.get("cash_provider_error"):
        reasons.add("CASH_PROVIDER_UNAVAILABLE")
    ttl_valid = type(max_age_sec) is int and max_age_sec > 0
    if not ttl_valid:
        reasons.add("CASH_TTL_INVALID")
    now_valid = isinstance(evaluated_at, datetime) and evaluated_at.utcoffset() is not None
    if not now_valid:
        reasons.add("CASH_EVALUATION_TIME_INVALID")
    observed_raw = context.get("cash_source_observed_at")
    observed = None
    try:
        if not isinstance(observed_raw, str):
            raise ValueError("cash time missing")
        observed = datetime.fromisoformat(observed_raw.replace("Z", "+00:00"))
        if observed.utcoffset() is None:
            raise ValueError("cash time requires timezone")
    except (ValueError, TypeError, OverflowError):
        reasons.add("CASH_OBSERVATION_MISSING")
        observed = None
    if observed is not None and now_valid:
        age = (evaluated_at - observed).total_seconds()
        if age < 0:
            reasons.add("CASH_OBSERVATION_IN_FUTURE")
        elif ttl_valid and age > max_age_sec:
            reasons.add("CASH_OBSERVATION_STALE")
    status = "unknown" if reasons - {"CASH_OBSERVATION_STALE"} else "stale" if reasons else "fresh"
    return {
        "status": status, "reason_codes": sorted(reasons),
        "source_observed_at": observed_raw if isinstance(observed_raw, str) else None,
        "evaluated_at": evaluated_at.isoformat() if now_valid else None,
        "max_age_sec": max_age_sec if ttl_valid else None,
    }


def evaluate_covered_call_stock_coverage(
    *, positions: Sequence[Mapping[str, Any]], snapshot: Mapping[str, Any],
    account: str, broker: str, symbol: str, currency: str,
) -> dict[str, Any]:
    """Prove existing call coverage once per account/symbol/currency pool.

    The host qualifies the stock snapshot's physical account, scope and time.
    Use total stock inventory: sellable quantity may already exclude the shares
    backing these calls. Open calls retain their obligation until ledger close,
    including expired calls awaiting settlement. No new shares are allocated.
    """
    from decimal import Decimal, InvalidOperation
    from domain.domain.option_position_identity import normalize_account, normalize_broker, normalize_currency
    from domain.domain.symbol_identity import canonical_symbol

    required = 0
    inventory = Decimal(0)
    selected_account, selected_broker = normalize_account(account), normalize_broker(broker)
    selected_symbol, selected_currency = canonical_symbol(symbol), normalize_currency(currency, strict=True)
    try:
        for row in positions:
            if (normalize_account(row.get("account")) != selected_account
                    or normalize_broker(row.get("broker")) != selected_broker
                    or canonical_symbol(row.get("symbol")) != selected_symbol
                    or row.get("side") != "short" or row.get("option_type") != "call"):
                continue
            row_currency = normalize_currency(row.get("currency"), strict=True)
            if row_currency != selected_currency:
                continue
            required += contract_share_quantity(row.get("contracts_open"), require_option_multiplier(row.get("multiplier")))
        for row in snapshot["rows"]:
            instrument = row["instrument_ref"]
            if instrument.get("asset_type") != "stock" or canonical_symbol(instrument.get("symbol")) != selected_symbol:
                continue
            if normalize_currency(instrument.get("currency"), strict=True) != selected_currency:
                continue
            quantity = Decimal(str(row["quantity"]))
            if not quantity.is_finite() or quantity < 0 or row.get("position_side") not in {"long", "short"}:
                raise ValueError("invalid stock inventory")
            inventory += quantity if row["position_side"] == "long" else -quantity
        if required <= 0:
            raise ValueError("no verified call obligation")
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return {"status": "unavailable", "reason_codes": ["stock_coverage_evidence_invalid"],
            "required_shares": None, "available_shares": None}
    covered = inventory >= required
    return {"status": "covered" if covered else "insufficient",
        "reason_codes": [] if covered else ["insufficient_stock_coverage"],
        "required_shares": required, "available_shares": float(max(inventory, Decimal(0))),
        "account": selected_account, "broker": selected_broker, "symbol": selected_symbol,
        "currency": selected_currency, "basis": "qualified_broker_stock_and_canonical_open_calls"}


def _reconcile_booked_positions(
    facts, snapshot, ref, market, pooled_cash, call_symbol, check_account_capacity, reasons,
):
    from collections import defaultdict
    from decimal import Decimal

    def key(contract: Mapping[str, Any], side: str, multiplier: Any, currency: Any) -> tuple[Any, ...]:
        return (contract.get("underlying_symbol") or contract.get("symbol"), contract.get("option_type"),
                Decimal(str(contract.get("strike"))), contract.get("expiration_ymd"), side,
                Decimal(str(multiplier)), currency)

    actual, recorded = defaultdict(int), defaultdict(int)
    shares, call_claims, put_claims = defaultdict(Decimal), defaultdict(int), defaultdict(Decimal)
    for row in snapshot.get("rows") or []:
        instrument = row["instrument_ref"]
        if not check_account_capacity and instrument["asset_type"] == "stock":
            continue
        if not pooled_cash and (str(instrument.get("market") or "").lower() != market
                or instrument.get("symbol") != call_symbol):
            continue
        quantity = Decimal(str(row["quantity"]))
        if (not quantity.is_finite() or quantity < 0
                or instrument["asset_type"] == "option" and quantity != quantity.to_integral_value()):
            raise ValueError("capacity_quantity_invalid")
        if instrument["asset_type"] == "option":
            actual[key(instrument, row["position_side"], instrument["multiplier"], instrument["currency"])] += int(quantity)
        elif row["position_side"] == "long":
            # Total observed inventory is the basis for existing obligations;
            # can_sell_qty is not reduced by those obligations a second time.
            shares[instrument["symbol"]] += quantity
    for item in facts:
        if item["contracts_open"] <= 0 or (not pooled_cash and item["contract_key"]["underlying_symbol"] != call_symbol):
            continue
        if item.get("broker_account_ref") != ref:
            reasons.add("ledger_capacity_account_unproven")
            continue
        contract = item["contract_key"]
        recorded[key(contract, item["position_side"], item["multiplier"], item["currency"])] += item["contracts_open"]
        if item["position_side"] == "short":
            quantity = contract_share_quantity(item["contracts_open"], item["multiplier"])
            if contract["option_type"] == "call":
                call_claims[contract["underlying_symbol"]] += quantity
            else:
                put_claims[item["currency"]] += Decimal(str(contract["strike"])) * quantity
    if dict(actual) != dict(recorded):
        reasons.add("broker_ledger_positions_mismatch")
    return shares, call_claims, put_claims


def evaluate_booked_option_capacity(
    *, fact: Mapping[str, Any], facts: Sequence[Mapping[str, Any]],
    snapshot: Mapping[str, Any], wheel_read_model: Mapping[str, Any],
    cash_usable: bool | None, cash_by_currency: Mapping[str, Any] | None,
    convert_currency: Callable[[float, str, str], float | None], fx_status: str | None,
    consumed_reservation: Mapping[str, Any] | None = None,
    check_account_capacity: bool = True,
    _booked_positions: dict | None = None,
) -> dict[str, Any]:
    """Reconcile booked obligations and assess capacity from qualified evidence.

    The caller qualifies account identity, scope and freshness before invoking
    this pure calculation. Combo membership only reconciles existing positions;
    Wheel also checks inventory/cash plus unconsumed reservations. Missing
    evidence is not a proven shortage. ``cash_usable=None`` retains an invalid
    cash qualification until cash is actually needed, after reconciliation.
    """
    from decimal import Decimal
    from domain.domain.symbol_identity import symbol_market
    from domain.domain.wheel.intents import attribution_reservation_claims

    reasons: set[str] = set()
    ref = fact.get("broker_account_ref") or {}
    market = str(symbol_market(fact["contract_key"]["underlying_symbol"]) or "").lower()
    pooled_cash = fact["contract_key"]["option_type"] == "put"
    call_symbol = fact["contract_key"]["underlying_symbol"] if not pooled_cash else None

    evidence_complete = False
    try:
        # The view owns one facts list and one broker snapshot. A standalone
        # evaluation, including write revalidation, reconciles them afresh.
        cache_key = None
        if _booked_positions is not None and all(type(value) in (str, type(None)) for value in ref.values()):
            cache_key = (check_account_capacity, pooled_cash, call_symbol, frozenset(ref.items()))
        booked = _booked_positions.get(cache_key) if cache_key is not None else None
        if booked is None:
            shares, call_claims, put_claims = _reconcile_booked_positions(
                facts, snapshot, ref, market, pooled_cash, call_symbol, check_account_capacity, reasons,
            )
            if cache_key is not None:
                _booked_positions[cache_key] = (shares, call_claims, put_claims, tuple(reasons))
        else:
            shares, call_claims, put_claims, booked_errors = booked
            reasons.update(booked_errors)
        if reasons or not check_account_capacity:
            # Combo membership records existing fills, not permission to open more risk.
            return {"status": "available" if not reasons else "unavailable", "reason_codes": sorted(reasons),
                    "evidence_complete": not reasons}
        reserved_calls, reserved_puts = attribution_reservation_claims(
            fact=fact, wheel_read_model=wheel_read_model, consumed_reservation=consumed_reservation,
        )
        if cache_key is not None:
            call_claims = call_claims.copy()
            put_claims = put_claims.copy()
        for symbol, quantity in reserved_calls.items():
            call_claims[symbol] += quantity
        for currency, amount in reserved_puts.items():
            put_claims[currency] += amount
        if fact["contract_key"]["option_type"] == "call":
            symbol = fact["contract_key"]["underlying_symbol"]
            evidence_complete = True
            if call_claims[symbol] > shares.get(symbol, 0):
                reasons.add("account_stock_capacity_exceeded")
        else:
            if cash_usable is None:
                raise ValueError("cash qualification invalid")
            if not cash_usable:
                return {"status": "unavailable", "reason_codes": ["cash_capacity_unavailable"],
                        "evidence_complete": False}
            native = fact["currency"]
            required = Decimal(str(fact["contract_key"]["strike"])) * contract_share_quantity(fact["contracts_open"], fact["multiplier"])
            secured = {currency: float(amount) for currency, amount in put_claims.items()}
            secured[native] = float(put_claims[native] - required)
            available = compute_sell_put_effective_cash(cash_by_currency=cash_by_currency,
                cash_secured_by_currency=secured, native_currency=native, cash_required_native=float(required),
                convert_currency=convert_currency,
                fx_status=fx_status,
                cross_currency_fx_haircut_pct=fact.get("cross_currency_fx_haircut_pct", 0.0))
            if not available.available or available.cash_free is None:
                reasons.add("cash_capacity_unavailable")
            else:
                evidence_complete = True
            if evidence_complete and Decimal(str(available.cash_free)) < required:
                reasons.add("account_cash_capacity_exceeded")
    except (KeyError, TypeError, ValueError, ArithmeticError):
        reasons.add("capacity_basis_unavailable")
        evidence_complete = False
    return {"status": "available" if not reasons else "unavailable", "reason_codes": sorted(reasons),
            "evidence_complete": evidence_complete}
