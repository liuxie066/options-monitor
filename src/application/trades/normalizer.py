from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from domain.domain.ledger.position_fields import normalize_option_type
from domain.domain.option_position_identity import normalize_broker, normalize_currency
from domain.domain.trade_execution import (
    _FUTU_ECONOMIC_ALIASES,
    _SYMBOL_KEYS,
    _futu_asset_type,
    _futu_execution_input,
    _is_standard_execution,
    _parse_futu_option_code,
    _source_multiplier_errors,
    canonical_decimal,
    canonical_trade_execution_content as canonical_trade_execution_content,
    canonical_utc_instant,
    execution_economic_content,
    execution_identity_from_input,
    execution_source_identity_conflicts,
    normalize_execution_input,
    normalize_persisted_execution_input,
    execution_instant_milliseconds,
)
from src.application.multiplier_cache import resolve_multiplier_with_source_and_diagnostics
from domain.domain.trade_contract_identity import (
    require_option_multiplier,
    normalize_contract_expiration,
    normalize_position_effect,
    normalize_trade_side,
)
from src.application.trades.account_mapping import resolve_internal_account
from domain.domain.trade_account_identity import (
    extract_primary_account_id,
    extract_visible_account_fields,
)
from domain.domain.symbol_identity import (
    normalize_symbol_candidate,
    pick_first_normalized_symbol,
    resolve_symbol_identity,
    symbol_currency,
)
from src.application.ledger.api import stored_order_identities_by_namespace
from src.application.symbol_aliases import symbol_aliases_from_config
from src.application.trades.field_normalization import (
    normalize_optional_float,
    normalize_optional_int,
    normalize_optional_text,
)


def _pick(src: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in src and src.get(key) not in (None, ""):
            return src.get(key)
    return None


@dataclass(frozen=True)
class NormalizedTradeDeal:
    broker: str
    futu_account_id: str | None
    internal_account: str | None
    deal_id: str | None
    order_id: str | None
    symbol: str | None
    option_type: str | None
    side: str | None
    position_effect: str | None
    contracts: int | None
    price: float | None
    strike: float | None
    multiplier: int | None
    multiplier_source: str | None
    expiration_ymd: str | None
    currency: str | None
    trade_time_ms: int | None
    raw_payload: dict[str, Any]
    visible_account_fields: dict[str, str] = field(default_factory=dict)
    account_mapping_keys: list[str] = field(default_factory=list)
    normalization_diagnostics: dict[str, Any] = field(default_factory=dict)
    asset_type: str | None = None
    execution_input: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_STANDARD_PHYSICAL_ACCOUNT_KEYS = (
    "futu_account_id",
    "trd_acc_id",
    "acc_id",
    "account_id",
    "trade_acc_id",
    "accID",
)


def _is_invalid_account_scalar(value: Any) -> bool:
    if value is None or value == "":
        return False
    if isinstance(value, bool):
        return True
    return not isinstance(value, (str, int))


def _standard_account_reference_errors(
    src: Mapping[str, Any],
    execution: Mapping[str, Any],
) -> list[str]:
    """Reconcile all explicit synonymous account references across top-level and nested execution_input."""
    errors: list[str] = []
    exec_ref = execution.get("broker_account_ref")
    refs: list[Mapping[str, Any]] = [exec_ref] if isinstance(exec_ref, Mapping) else []
    raw_nested_exec = src.get("execution_input")
    flat_containers: list[Mapping[str, Any]] = [src]
    if isinstance(raw_nested_exec, Mapping):
        nested_ref = raw_nested_exec.get("broker_account_ref")
        if isinstance(nested_ref, Mapping) and nested_ref is not exec_ref:
            refs.append(nested_ref)
        if raw_nested_exec is not src:
            flat_containers.append(raw_nested_exec)
    if "broker_account_ref" in src:
        top_ref = src.get("broker_account_ref")
        if top_ref not in (None, {}) and not isinstance(top_ref, Mapping):
            errors.append("invalid:broker_account_ref:malformed_top_level")
        elif isinstance(top_ref, Mapping):
            if _is_invalid_account_scalar(top_ref.get("external_account_id")):
                errors.append("invalid:broker_account_ref.external_account_id:string_required")
            refs.append(top_ref)

    brokers: set[str] = set()
    for val in (
        *(ref.get("broker_id") for ref in refs),
        *(container.get("broker_id") for container in flat_containers),
        *(container.get("broker") for container in flat_containers),
    ):
        if _is_invalid_account_scalar(val):
            errors.append("invalid:broker_account_ref.broker_id:string_required")
            continue
        if val not in (None, ""):
            normalized = normalize_broker(val)
            if normalized:
                brokers.add(normalized)
    if len(brokers) > 1:
        errors.append("invalid:broker_account_ref:broker_conflict")
    effective_broker = next(iter(brokers), "") if len(brokers) == 1 else ""

    account_labels: set[str] = set()
    for val in (
        *(ref.get("account_label") for ref in refs),
        *(container.get("account_label") for container in flat_containers),
        *(container.get("internal_account") for container in flat_containers),
    ):
        if _is_invalid_account_scalar(val):
            errors.append("invalid:broker_account_ref.account_label:string_required")
            continue
        if val is not None:
            text = str(val).strip().lower()
            if text:
                account_labels.add(text)

    physical_sources: list[Any] = [
        *(ref.get("external_account_id") for ref in refs),
        *(container.get("external_account_id") for container in flat_containers),
    ]
    if effective_broker == "富途" or not effective_broker:
        physical_sources.extend(
            container.get(key)
            for container in flat_containers
            for key in _STANDARD_PHYSICAL_ACCOUNT_KEYS
        )
    else:
        physical_sources.extend(container.get("futu_account_id") for container in flat_containers)
    physical_ids: set[str] = set()
    for val in physical_sources:
        if _is_invalid_account_scalar(val):
            errors.append("invalid:broker_account_ref.external_account_id:string_required")
            continue
        if val is not None:
            text = str(val).strip()
            if text:
                physical_ids.add(text)

    for container in flat_containers:
        raw_account_val = container.get("account")
        if _is_invalid_account_scalar(raw_account_val):
            errors.append("invalid:broker_account_ref.account:string_required")
        elif raw_account_val is not None:
            raw_account = str(raw_account_val).strip()
            if raw_account:
                if effective_broker == "富途" and raw_account.isdigit() and raw_account.lower() not in account_labels:
                    physical_ids.add(raw_account)
                else:
                    account_labels.add(raw_account.lower())

    if len(physical_ids) > 1:
        errors.append("invalid:broker_account_ref:external_account_id_conflict")
    if len(account_labels) > 1:
        errors.append("invalid:broker_account_ref:account_label_conflict")

    environments: set[str] = set()
    for val in (
        *(ref.get("environment") for ref in refs),
        *(container.get("environment") for container in flat_containers),
        *(container.get("trd_env") for container in flat_containers),
    ):
        if _is_invalid_account_scalar(val):
            errors.append("invalid:broker_account_ref.environment:string_required")
            continue
        if val is not None:
            text = str(val).strip().upper()
            if text:
                environments.add(text)
    if len(environments) > 1:
        errors.append("invalid:broker_account_ref:environment_conflict")

    broker_account_ids: set[str] = set()
    for val in (
        *(ref.get("broker_account_id") for ref in refs),
        *(container.get("broker_account_id") for container in flat_containers),
    ):
        if _is_invalid_account_scalar(val):
            errors.append("invalid:broker_account_ref.broker_account_id:string_required")
            continue
        if val is not None:
            text = str(val).strip()
            if text:
                broker_account_ids.add(text)
    if len(broker_account_ids) > 1:
        errors.append("invalid:broker_account_ref:broker_account_id_conflict")

    return list(dict.fromkeys(errors))


_FLAT_OPTION_CODE_KEYS = (
    "code",
    "stock_code",
    "option_code",
    "contract_code",
    "option_contract_code",
)
_FLAT_SYMBOL_KEYS = (
    "symbol",
    "underlying",
    "underlier",
    "underlying_symbol",
    "owner_symbol",
    "owner_stock_code",
    "owner_stock_code_full",
    "underlying_stock_code",
    "owner_code",
    "underlying_code",
)
_FLAT_OPTION_TYPE_KEYS = ("option_type", "right", "put_call", "call_or_put")
_FLAT_STRIKE_KEYS = ("strike", "strike_price")
_FLAT_EXPIRATION_KEYS = ("expiration_ymd", "expiration", "expiry", "expiry_date")
_FLAT_MULTIPLIER_KEYS_OPTION = ("multiplier", "contract_multiplier", "lot_size")
_FLAT_MULTIPLIER_KEYS_STOCK = ("multiplier", "contract_multiplier")
_FLAT_CURRENCY_KEYS = ("currency", "currency_code", "ccy")
_FLAT_ASSET_TYPE_KEYS = ("asset_type", "security_type", "stock_type", "sec_type")
_FLAT_DEAL_NAMESPACE_KEYS = (
    "external_id_namespace",
    "execution_id_namespace",
    "deal_id_namespace",
    "external_execution_namespace",
)
_FLAT_ORDER_NAMESPACE_KEYS = ("external_order_namespace", "order_id_namespace")
_DISPLAY_NAME_SYMBOL_KEYS = frozenset({
    "owner_stock_name",
    "underlying_stock_name",
    "owner_name",
    "stock_name",
    "name",
})


def _relevant_configured_symbol_aliases(
    symbol_aliases: Mapping[str, Any] | None,
    *,
    target_symbols: tuple[str | None, ...],
) -> dict[str, str]:
    if not isinstance(symbol_aliases, Mapping) or not symbol_aliases:
        return {}
    canonical_targets = {
        resolved
        for raw_target in target_symbols
        if raw_target not in (None, "")
        for resolved in [
            normalize_symbol_candidate(raw_target, symbol_aliases=symbol_aliases)
            or str(raw_target).strip().upper()
        ]
        if resolved
    }
    if not canonical_targets:
        return {}
    out: dict[str, str] = {}
    for raw_key, raw_val in symbol_aliases.items():
        alias_key = str(raw_key or "").strip().upper()
        if not alias_key or raw_val in (None, ""):
            continue
        resolved_val = (
            normalize_symbol_candidate(raw_val, symbol_aliases=symbol_aliases)
            or str(raw_val).strip().upper()
        )
        if resolved_val in canonical_targets:
            out[alias_key] = resolved_val
    return out


def _validated_broker_deal_completion_allocation(
    src: Mapping[str, Any],
    execution: Mapping[str, Any],
) -> str | None:
    expected_qty = execution.get("quantity")
    if not expected_qty:
        return None
    completion = src.get("broker_deal_completion")
    if not isinstance(completion, Mapping) or not completion:
        return None
    try:
        raw_expected = completion.get("expected_contracts")
        raw_allocated = completion.get("allocated_contracts")
        comp_expected = canonical_decimal(str(raw_expected) if isinstance(raw_expected, float) else raw_expected)
        comp_allocated = canonical_decimal(str(raw_allocated) if isinstance(raw_allocated, float) else raw_allocated)
    except ValueError:
        return None
    if not comp_expected or not comp_allocated or comp_expected != expected_qty:
        return None
    alloc_dec = Decimal(comp_allocated)
    exp_dec = Decimal(comp_expected)
    if alloc_dec <= 0 or alloc_dec > exp_dec:
        return None
    inst = execution.get("instrument_ref") if isinstance(execution.get("instrument_ref"), Mapping) else {}
    is_option = str(inst.get("asset_type") or "").strip().lower() == "option"
    if is_option and alloc_dec != alloc_dec.to_integral_value():
        return None
    split_count = completion.get("split_count")
    if split_count is not None:
        if type(split_count) is not int or split_count <= 0:
            return None
    split_index = completion.get("split_index")
    if split_index is not None:
        if type(split_index) is not int or split_index <= 0:
            return None
        if split_count is not None and split_index > split_count:
            return None
    if split_count is not None:
        if split_count == 1:
            if alloc_dec != exp_dec:
                return None
        else:
            if alloc_dec >= exp_dec:
                return None
            if is_option and (exp_dec - alloc_dec) < Decimal(split_count - 1):
                return None
    elif split_index is not None and split_index > 1:
        if alloc_dec >= exp_dec:
            return None
    return comp_allocated


def _is_legal_broker_deal_completion_quantity(
    src: Mapping[str, Any],
    *,
    expected_qty: str | None,
    allocated_qty: str | None,
) -> bool:
    if not expected_qty or not allocated_qty:
        return False
    comp_allocated = _validated_broker_deal_completion_allocation(src, {"quantity": expected_qty})
    return comp_allocated is not None and comp_allocated == allocated_qty


def _has_full_top_level_standard_execution_declaration(src: Mapping[str, Any]) -> bool:
    if not isinstance(src.get("execution_input"), Mapping):
        return False
    schema_version = str(src.get("schema_version") or "").strip()
    return schema_version == "trade_execution.v1" or schema_version.startswith("trade_execution.")


def _top_level_price_alias_conflict(src: Mapping[str, Any], execution: Mapping[str, Any]) -> bool:
    parsed_prices: set[str] = set()
    for price_key in _FUTU_ECONOMIC_ALIASES["price"]:
        raw_price = src.get(price_key)
        if raw_price in (None, ""):
            continue
        try:
            norm_price = canonical_decimal(str(raw_price) if isinstance(raw_price, float) else raw_price)
        except ValueError:
            return True
        if norm_price is not None:
            parsed_prices.add(norm_price)
    if len(parsed_prices) > 1:
        return True
    if len(parsed_prices) == 1:
        norm_price = next(iter(parsed_prices))
        if execution.get("price") is not None and norm_price != execution.get("price"):
            return True
    return False


def _top_level_quantity_alias_conflict(src: Mapping[str, Any], execution: Mapping[str, Any]) -> bool:
    parsed_quantities: set[str] = set()
    for qty_key in _FUTU_ECONOMIC_ALIASES["quantity"]:
        raw_qty = src.get(qty_key)
        if raw_qty in (None, ""):
            continue
        try:
            norm_qty = canonical_decimal(str(raw_qty) if isinstance(raw_qty, float) else raw_qty)
        except ValueError:
            return True
        if norm_qty is not None:
            parsed_quantities.add(norm_qty)
    if len(parsed_quantities) > 1:
        return True
    if len(parsed_quantities) == 1:
        norm_qty = next(iter(parsed_quantities))
        completion = src.get("broker_deal_completion")
        if isinstance(completion, Mapping) and completion:
            alloc_qty = _validated_broker_deal_completion_allocation(src, execution)
            if alloc_qty is None or norm_qty != alloc_qty:
                return True
        elif execution.get("quantity") is not None and norm_qty != execution.get("quantity"):
            return True
    return False


def _flat_contract_fields_conflict(
    src: Mapping[str, Any],
    execution: Mapping[str, Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
) -> bool:
    """Reconcile all explicit flat contract fields against each other and execution_input.instrument_ref."""
    nested_inst = execution.get("instrument_ref") if isinstance(execution.get("instrument_ref"), Mapping) else {}
    nested_asset_type = str(nested_inst.get("asset_type") or "").strip().lower()
    nested_raw_symbol = str(nested_inst.get("symbol") or "").strip().upper()
    nested_symbol = (
        normalize_symbol_candidate(nested_raw_symbol, symbol_aliases=symbol_aliases)
        or nested_raw_symbol
    )
    nested_market = str(nested_inst.get("market") or "").strip().upper()
    nested_option_type = str(nested_inst.get("option_type") or "").strip().lower()
    nested_strike = nested_inst.get("strike")
    nested_expiration = normalize_contract_expiration(nested_inst.get("expiration_ymd"))
    nested_multiplier = nested_inst.get("multiplier")
    nested_source_code = str(nested_inst.get("source_code") or "").strip().upper()
    nested_inst_ccy = nested_inst.get("currency")
    nested_exec_ccy = execution.get("currency")
    nested_currencies = {
        normalize_currency(ccy)
        for ccy in (nested_inst_ccy, nested_exec_ccy)
        if ccy not in (None, "")
    }

    parsed_asset_types: set[str] = set()
    parsed_symbols: set[str] = set()
    parsed_markets: set[str] = set()
    parsed_option_types: set[str] = set()
    parsed_strikes: set[str] = set()
    parsed_expirations: set[str] = set()
    parsed_multipliers: set[str] = set()
    parsed_currencies: set[str] = set()

    def _consume_option_code(raw_code: str, opt_info: Mapping[str, Any]) -> bool:
        parsed_asset_types.add("option")
        ident = resolve_symbol_identity(raw_code, symbol_aliases=symbol_aliases)
        sym = (
            ident.canonical
            if ident is not None
            else normalize_symbol_candidate(opt_info.get("option_code_root"), symbol_aliases=symbol_aliases)
        )
        if not sym:
            return False
        parsed_symbols.add(sym)
        if opt_info.get("option_code_market"):
            parsed_markets.add(str(opt_info["option_code_market"]).strip().upper())
        if opt_info.get("option_type"):
            parsed_option_types.add(str(opt_info["option_type"]).strip().lower())
        if opt_info.get("strike"):
            parsed_strikes.add(str(opt_info["strike"]))
        if opt_info.get("expiration_ymd"):
            parsed_expirations.add(str(opt_info["expiration_ymd"]))
        return True

    for at_key in _FLAT_ASSET_TYPE_KEYS:
        raw_val = src.get(at_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            return True
        kind = raw_val.strip().lower().rsplit(".", 1)[-1]
        allowed = (
            {"stock": "stock", "etf": "stock", "equity": "stock", "option": "option"}
            if at_key == "asset_type"
            else {"stock": "stock", "etf": "stock", "equity": "stock", "option": "option", "drvt": "option"}
        )
        norm_at = allowed.get(kind)
        if norm_at is None:
            return True
        parsed_asset_types.add(norm_at)

    for code_key in _FLAT_OPTION_CODE_KEYS:
        raw_val = src.get(code_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            return True
        opt_info = _parse_futu_option_code(raw_val)
        if opt_info:
            if not _consume_option_code(raw_val, opt_info):
                return True
        elif code_key in {"option_code", "contract_code", "option_contract_code"}:
            upper = raw_val.strip().upper()
            if not (nested_source_code and upper == nested_source_code):
                return True
        else:
            upper = raw_val.strip().upper()
            ident = resolve_symbol_identity(raw_val, symbol_aliases=symbol_aliases)
            if ident is not None:
                parsed_symbols.add(ident.canonical)
                if upper.startswith(("US.", "HK.", "SH.", "SZ.")) or upper.endswith((".HK", ".US")):
                    parsed_markets.add(ident.market)
            elif not (upper and upper in {nested_source_code, nested_raw_symbol}):
                return True

    for sym_key in _FLAT_SYMBOL_KEYS:
        raw_val = src.get(sym_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            return True
        opt_info = _parse_futu_option_code(raw_val)
        if opt_info:
            if not _consume_option_code(raw_val, opt_info):
                return True
            continue
        upper = raw_val.strip().upper()
        ident = resolve_symbol_identity(raw_val, symbol_aliases=symbol_aliases)
        if ident is not None:
            parsed_symbols.add(ident.canonical)
            if upper.startswith(("US.", "HK.", "SH.", "SZ.")) or upper.endswith((".HK", ".US")):
                parsed_markets.add(ident.market)
        elif nested_raw_symbol and upper == nested_raw_symbol:
            parsed_symbols.add(nested_symbol)
        else:
            return True

    for opt_key in _FLAT_OPTION_TYPE_KEYS:
        raw_val = src.get(opt_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            return True
        candidate = raw_val.strip().rsplit(".", 1)[-1]
        try:
            norm_opt = normalize_option_type(candidate, strict=True)
        except Exception:
            return True
        if norm_opt not in {"put", "call"}:
            return True
        parsed_option_types.add(norm_opt)

    for strike_key in _FLAT_STRIKE_KEYS:
        raw_val = src.get(strike_key)
        if raw_val in (None, ""):
            continue
        try:
            norm_strike = canonical_decimal(str(raw_val) if isinstance(raw_val, float) else raw_val)
        except ValueError:
            return True
        if norm_strike is None or Decimal(norm_strike) <= 0:
            return True
        parsed_strikes.add(norm_strike)

    for exp_key in _FLAT_EXPIRATION_KEYS:
        raw_val = src.get(exp_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool):
            return True
        norm_exp = normalize_contract_expiration(raw_val)
        if not norm_exp:
            return True
        parsed_expirations.add(norm_exp)

    raw_market = src.get("market")
    if raw_market not in (None, ""):
        if isinstance(raw_market, bool) or not isinstance(raw_market, str):
            return True
        norm_market = raw_market.strip().upper()
        if norm_market:
            parsed_markets.add(norm_market)

    mult_keys = _FLAT_MULTIPLIER_KEYS_STOCK if nested_asset_type == "stock" else _FLAT_MULTIPLIER_KEYS_OPTION
    for mult_key in mult_keys:
        raw_val = src.get(mult_key)
        if raw_val in (None, ""):
            continue
        try:
            norm_mult = canonical_decimal(str(raw_val) if isinstance(raw_val, float) else raw_val)
        except ValueError:
            return True
        if norm_mult is None or Decimal(norm_mult) <= 0 or Decimal(norm_mult) != Decimal(norm_mult).to_integral_value():
            return True
        parsed_multipliers.add(norm_mult)

    for ccy_key in _FLAT_CURRENCY_KEYS:
        raw_val = src.get(ccy_key)
        if raw_val in (None, ""):
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, str):
            return True
        try:
            norm_ccy = normalize_currency(raw_val)
        except Exception:
            return True
        if not norm_ccy:
            return True
        parsed_currencies.add(norm_ccy)

    if len(parsed_asset_types) > 1:
        return True
    if parsed_asset_types and nested_asset_type and next(iter(parsed_asset_types)) != nested_asset_type:
        return True
    if nested_asset_type == "stock" and (
        parsed_option_types or parsed_strikes or parsed_expirations or parsed_multipliers
    ):
        return True
    if len(parsed_symbols) > 1:
        return True
    if parsed_symbols and nested_symbol and next(iter(parsed_symbols)) != nested_symbol:
        return True
    if len(parsed_markets) > 1:
        return True
    if parsed_markets and nested_market and next(iter(parsed_markets)) != nested_market:
        return True
    if len(parsed_option_types) > 1:
        return True
    if parsed_option_types and nested_option_type and next(iter(parsed_option_types)) != nested_option_type:
        return True
    if len(parsed_strikes) > 1:
        return True
    if parsed_strikes and nested_strike is not None and next(iter(parsed_strikes)) != nested_strike:
        return True
    if len(parsed_expirations) > 1:
        return True
    if parsed_expirations and nested_expiration and next(iter(parsed_expirations)) != nested_expiration:
        return True
    if len(parsed_multipliers) > 1:
        return True
    if parsed_multipliers and nested_multiplier is not None and next(iter(parsed_multipliers)) != nested_multiplier:
        return True
    if len(parsed_currencies) > 1:
        return True
    if parsed_currencies and nested_currencies and not parsed_currencies.issubset(nested_currencies):
        return True
    return False


def _partial_instrument_ref_conflict(
    top_inst: Any,
    nested_inst: Mapping[str, Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
) -> bool:
    if top_inst in (None, {}):
        return False
    if not isinstance(top_inst, Mapping):
        return True
    raw_asset_type = top_inst.get("asset_type")
    if raw_asset_type not in (None, ""):
        if isinstance(raw_asset_type, bool) or not isinstance(raw_asset_type, str):
            return True
        norm_asset_type = raw_asset_type.strip().lower()
        if norm_asset_type not in {"stock", "option"}:
            return True
        if nested_inst.get("asset_type") and norm_asset_type != nested_inst.get("asset_type"):
            return True
    raw_sym = top_inst.get("symbol")
    if raw_sym not in (None, ""):
        if isinstance(raw_sym, bool) or not isinstance(raw_sym, str):
            return True
        norm_sym = normalize_symbol_candidate(raw_sym, symbol_aliases=symbol_aliases) or raw_sym.strip().upper()
        nested_raw_sym = nested_inst.get("symbol")
        if nested_raw_sym:
            nested_norm_sym = (
                normalize_symbol_candidate(nested_raw_sym, symbol_aliases=symbol_aliases)
                or str(nested_raw_sym).strip().upper()
            )
            if norm_sym != nested_norm_sym:
                return True
    raw_market = top_inst.get("market")
    if raw_market not in (None, ""):
        if isinstance(raw_market, bool) or not isinstance(raw_market, str):
            return True
        norm_val = raw_market.strip().upper()
        if nested_inst.get("market") and norm_val != nested_inst.get("market"):
            return True
    raw_ccy = top_inst.get("currency")
    if raw_ccy not in (None, ""):
        try:
            norm_ccy = normalize_currency(raw_ccy)
        except Exception:
            return True
        if nested_inst.get("currency") and norm_ccy != nested_inst.get("currency"):
            return True
    raw_opt_type = top_inst.get("option_type")
    if raw_opt_type not in (None, ""):
        if isinstance(raw_opt_type, bool) or not isinstance(raw_opt_type, str):
            return True
        opt_lower = raw_opt_type.strip().lower()
        norm_opt_type = {"p": "put", "c": "call"}.get(opt_lower, opt_lower)
        if norm_opt_type not in {"put", "call"} or nested_inst.get("asset_type") == "stock":
            return True
        if nested_inst.get("option_type") and norm_opt_type != nested_inst.get("option_type"):
            return True
    raw_strike = top_inst.get("strike")
    if raw_strike not in (None, ""):
        if nested_inst.get("asset_type") == "stock":
            return True
        try:
            norm_strike = canonical_decimal(str(raw_strike) if isinstance(raw_strike, float) else raw_strike)
        except ValueError:
            return True
        if norm_strike is None or Decimal(norm_strike) <= 0:
            return True
        if nested_inst.get("strike") is not None and norm_strike != nested_inst.get("strike"):
            return True
    raw_exp = top_inst.get("expiration_ymd")
    if raw_exp not in (None, ""):
        if nested_inst.get("asset_type") == "stock":
            return True
        norm_exp = normalize_contract_expiration(raw_exp)
        if not norm_exp:
            return True
        if nested_inst.get("expiration_ymd") and norm_exp != nested_inst.get("expiration_ymd"):
            return True
    raw_mult = top_inst.get("multiplier")
    if raw_mult not in (None, ""):
        if nested_inst.get("asset_type") == "stock":
            return True
        try:
            norm_mult = canonical_decimal(str(raw_mult) if isinstance(raw_mult, float) else raw_mult)
        except ValueError:
            return True
        if norm_mult is None or Decimal(norm_mult) <= 0 or Decimal(norm_mult) != Decimal(norm_mult).to_integral_value():
            return True
        if nested_inst.get("multiplier") is not None and norm_mult != nested_inst.get("multiplier"):
            return True
    if "deliverable" in top_inst and top_inst.get("deliverable") is not None:
        if nested_inst.get("asset_type") == "stock":
            return True
        top_deliv = top_inst.get("deliverable")
        if not isinstance(top_deliv, Mapping):
            return True
        norm_deliv = dict(top_deliv)
        for num_key in ("quantity", "amount", "multiplier", "ratio"):
            if num_key in norm_deliv and norm_deliv[num_key] not in (None, ""):
                try:
                    raw_num = norm_deliv[num_key]
                    norm_deliv[num_key] = canonical_decimal(str(raw_num) if isinstance(raw_num, float) else raw_num)
                except ValueError:
                    return True
        if norm_deliv != nested_inst.get("deliverable"):
            return True
    return False


def _standard_declaration_alias_errors(
    container: Mapping[str, Any],
    execution: Mapping[str, Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
    require_same_deal_namespace: bool = False,
) -> list[str]:
    """Validate flat economic, contract, namespace, and order aliases on a raw standard declaration container."""
    errors: list[str] = []
    nested_order_ns = str(execution.get("external_order_namespace") or "").strip()
    nested_order_id = str(execution.get("external_order_id") or "").strip()
    nested_deal_ns = str(execution.get("external_id_namespace") or "").strip()

    if execution_source_identity_conflicts(container, execution):
        errors.append("invalid:execution_input:top_level_identity_conflict")

    if _top_level_price_alias_conflict(container, execution):
        errors.append("invalid:execution_input:top_level_economic_conflict")
    if _top_level_quantity_alias_conflict(container, execution):
        errors.append("invalid:execution_input:top_level_economic_conflict")

    parsed_sides: set[str] = set()
    for side_key in ("side", "trd_side", "trade_side"):
        raw_side = container.get(side_key)
        if raw_side in (None, ""):
            continue
        if isinstance(raw_side, bool):
            errors.append("invalid:execution_input:top_level_economic_conflict")
            continue
        norm_side = normalize_trade_side(raw_side)
        if norm_side is None:
            errors.append("invalid:execution_input:top_level_economic_conflict")
            continue
        parsed_sides.add(norm_side)
    if len(parsed_sides) > 1 or (
        len(parsed_sides) == 1 and execution.get("side") and next(iter(parsed_sides)) != execution.get("side")
    ):
        errors.append("invalid:execution_input:top_level_economic_conflict")

    if _flat_contract_fields_conflict(container, execution, symbol_aliases=symbol_aliases):
        errors.append("invalid:execution_input:top_level_economic_conflict")

    deal_namespaces: set[str] = set()
    for ns_key in _FLAT_DEAL_NAMESPACE_KEYS:
        raw_ns = container.get(ns_key)
        if raw_ns in (None, ""):
            continue
        if isinstance(raw_ns, bool) or not isinstance(raw_ns, str):
            errors.append("invalid:execution_input:top_level_identity_conflict")
            continue
        norm_ns = raw_ns.strip()
        if norm_ns:
            deal_namespaces.add(norm_ns)
    if len(deal_namespaces) > 1 or (
        require_same_deal_namespace
        and len(deal_namespaces) == 1
        and nested_deal_ns
        and next(iter(deal_namespaces)) != nested_deal_ns
    ):
        errors.append("invalid:execution_input:top_level_identity_conflict")

    order_namespaces: set[str] = set()
    for ns_key in _FLAT_ORDER_NAMESPACE_KEYS:
        raw_ns = container.get(ns_key)
        if raw_ns in (None, ""):
            continue
        if isinstance(raw_ns, bool) or not isinstance(raw_ns, str):
            errors.append("invalid:execution_input:top_level_economic_conflict")
            continue
        norm_ns = raw_ns.strip()
        if norm_ns:
            order_namespaces.add(norm_ns)
    if len(order_namespaces) > 1 or (
        len(order_namespaces) == 1 and next(iter(order_namespaces)) != nested_order_ns
    ):
        errors.append("invalid:execution_input:top_level_economic_conflict")

    order_by_ns, order_alias_conflict = stored_order_identities_by_namespace(container)
    if order_alias_conflict:
        errors.append("invalid:execution_input:top_level_economic_conflict")
    elif nested_order_ns and any(ns != nested_order_ns and vals for ns, vals in order_by_ns.items()):
        errors.append("invalid:execution_input:top_level_economic_conflict")
    elif nested_order_id:
        eff_nested_ns = nested_order_ns or "futu.order"
        if any(val != nested_order_id for val in order_by_ns.get(eff_nested_ns, set())):
            errors.append("invalid:execution_input:top_level_economic_conflict")

    return list(dict.fromkeys(errors))


def _top_level_standard_execution_errors(
    src: Mapping[str, Any],
    execution: Mapping[str, Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
) -> list[str]:
    """Reconcile top-level and raw nested standard execution declarations before discarding aliases."""
    if "execution_input" not in src or src.get("execution_input") is None:
        return _standard_declaration_alias_errors(
            src,
            execution,
            symbol_aliases=symbol_aliases,
            require_same_deal_namespace=True,
        )
    nested_raw = src.get("execution_input")
    if nested_raw != {} and not isinstance(nested_raw, Mapping):
        return ["invalid:execution_input:mapping_required"]
    if not isinstance(nested_raw, Mapping):
        return _standard_declaration_alias_errors(
            src,
            execution,
            symbol_aliases=symbol_aliases,
            require_same_deal_namespace=True,
        )

    errors: list[str] = []
    errors.extend(
        _standard_declaration_alias_errors(
            nested_raw,
            execution,
            symbol_aliases=symbol_aliases,
            require_same_deal_namespace=True,
        )
    )
    has_top_standard_declaration = _has_full_top_level_standard_execution_declaration(src)

    nested_order_ns = str(execution.get("external_order_namespace") or "").strip()
    nested_order_id = str(execution.get("external_order_id") or "").strip()
    nested_deal_ns = str(execution.get("external_id_namespace") or "").strip()
    raw_completion = src.get("broker_deal_completion")
    split_allocated_qty: str | None = None
    if raw_completion not in (None, {}):
        split_allocated_qty = _validated_broker_deal_completion_allocation(src, execution)
        if split_allocated_qty is None:
            errors.append("invalid:execution_input:top_level_economic_conflict")

    if has_top_standard_declaration:
        top_payload = {key: value for key, value in src.items() if key != "execution_input"}
        top_exec = (
            normalize_execution_input(top_payload, source_payload=src)
            if top_payload.get("schema_version") not in (None, "")
            else normalize_persisted_execution_input(top_payload, source_payload=src)
        )
        errors.extend(top_exec["errors"])
        if execution_identity_from_input(top_exec) != execution_identity_from_input(execution):
            errors.append("invalid:execution_input:top_level_identity_conflict")
        top_content = execution_economic_content(top_exec)
        nested_content = execution_economic_content(execution)
        top_econ = dict(top_content["economic"])
        nested_econ = dict(nested_content["economic"])
        if top_econ.get("quantity") != nested_econ.get("quantity"):
            if _is_legal_broker_deal_completion_quantity(
                src,
                expected_qty=nested_econ.get("quantity"),
                allocated_qty=top_econ.get("quantity"),
            ):
                top_econ.pop("quantity", None)
                nested_econ.pop("quantity", None)
            else:
                errors.append("invalid:execution_input:top_level_economic_conflict")
        if symbol_aliases and top_econ != nested_econ:
            top_inst = dict(top_econ.get("instrument") or {})
            nested_inst = dict(nested_econ.get("instrument") or {})
            top_sym = top_inst.get("symbol")
            nested_sym = nested_inst.get("symbol")
            if top_sym and nested_sym and top_sym != nested_sym:
                top_resolved = normalize_symbol_candidate(top_sym, symbol_aliases=symbol_aliases)
                nested_resolved = normalize_symbol_candidate(nested_sym, symbol_aliases=symbol_aliases)
                if top_resolved and top_resolved == nested_resolved:
                    top_inst["symbol"] = top_resolved
                    nested_inst["symbol"] = nested_resolved
                    top_econ["instrument"] = top_inst
                    nested_econ["instrument"] = nested_inst
        if top_econ != nested_econ:
            errors.append("invalid:execution_input:top_level_economic_conflict")
        # Unidirectional enrichment (missing -> present) is allowed; erasing, swapping,
        # or cross-namespace conflicts remain strictly forbidden. Legal cross-zero split
        # child wrappers may supply outer open/close direction when nested effect is None.
        top_assoc = top_content["associations"]
        nested_assoc = nested_content["associations"]
        for assoc_key in ("external_order_namespace", "external_order_id", "position_effect"):
            top_val = top_assoc.get(assoc_key)
            nested_val = nested_assoc.get(assoc_key)
            if top_val is not None and top_val != nested_val:
                if (
                    assoc_key == "position_effect"
                    and nested_val is None
                    and top_val in {"open", "close"}
                    and split_allocated_qty is not None
                ):
                    continue
                errors.append("invalid:execution_input:top_level_economic_conflict")
        if (
            top_exec.get("quantity_unit") != execution.get("quantity_unit")
            or top_exec.get("data_type") != execution.get("data_type")
        ):
            errors.append("invalid:execution_input:top_level_economic_conflict")
        if _top_level_price_alias_conflict(src, execution) or _top_level_quantity_alias_conflict(src, execution):
            errors.append("invalid:execution_input:top_level_economic_conflict")
    else:
        # Partial or plain outer wrapper around execution_input: only check explicitly supplied fields.
        if "instrument_ref" in src and _partial_instrument_ref_conflict(
            src.get("instrument_ref"),
            execution.get("instrument_ref") if isinstance(execution.get("instrument_ref"), Mapping) else {},
            symbol_aliases=symbol_aliases,
        ):
            errors.append("invalid:execution_input:top_level_economic_conflict")

        raw_ext_order = src.get("external_order_id")
        if isinstance(raw_ext_order, bool):
            errors.append("invalid:execution_input:top_level_economic_conflict")
        else:
            top_ext_order = str(raw_ext_order or "").strip()
            if top_ext_order and top_ext_order != nested_order_id:
                errors.append("invalid:execution_input:top_level_economic_conflict")

        if _top_level_price_alias_conflict(src, execution):
            errors.append("invalid:execution_input:top_level_economic_conflict")

        if _top_level_quantity_alias_conflict(src, execution):
            errors.append("invalid:execution_input:top_level_economic_conflict")

        parsed_sides: set[str] = set()
        for side_key in ("side", "trd_side", "trade_side"):
            raw_side = src.get(side_key)
            if raw_side in (None, ""):
                continue
            if isinstance(raw_side, bool):
                errors.append("invalid:execution_input:top_level_economic_conflict")
                continue
            norm_side = normalize_trade_side(raw_side)
            if norm_side is None:
                errors.append("invalid:execution_input:top_level_economic_conflict")
                continue
            parsed_sides.add(norm_side)
        if len(parsed_sides) > 1 or (
            len(parsed_sides) == 1 and execution.get("side") and next(iter(parsed_sides)) != execution.get("side")
        ):
            errors.append("invalid:execution_input:top_level_economic_conflict")

        raw_effect = src.get("position_effect")
        if raw_effect not in (None, ""):
            norm_effect = normalize_position_effect(raw_effect)
            if norm_effect is None or (execution.get("position_effect") and norm_effect != execution.get("position_effect")):
                errors.append("invalid:execution_input:top_level_economic_conflict")

        raw_occurred = src.get("occurred_at_utc")
        if raw_occurred not in (None, ""):
            try:
                norm_occurred = canonical_utc_instant(raw_occurred)
            except ValueError:
                errors.append("invalid:execution_input:top_level_economic_conflict")
            else:
                if execution.get("occurred_at_utc") and norm_occurred != execution.get("occurred_at_utc"):
                    errors.append("invalid:execution_input:top_level_economic_conflict")

        raw_unit = src.get("quantity_unit")
        if raw_unit not in (None, ""):
            if isinstance(raw_unit, bool) or not isinstance(raw_unit, str):
                errors.append("invalid:execution_input:top_level_economic_conflict")
            else:
                norm_unit = raw_unit.strip().lower()
                if execution.get("quantity_unit") and norm_unit != str(execution.get("quantity_unit")).strip().lower():
                    errors.append("invalid:execution_input:top_level_economic_conflict")

        raw_dtype = src.get("data_type")
        if raw_dtype not in (None, ""):
            if isinstance(raw_dtype, bool) or not isinstance(raw_dtype, str):
                errors.append("invalid:execution_input:top_level_economic_conflict")
            else:
                norm_dtype = raw_dtype.strip().lower()
                if execution.get("data_type") and norm_dtype != str(execution.get("data_type")).strip().lower():
                    errors.append("invalid:execution_input:top_level_economic_conflict")

    if _flat_contract_fields_conflict(src, execution, symbol_aliases=symbol_aliases):
        errors.append("invalid:execution_input:top_level_economic_conflict")

    top_deal_namespaces: set[str] = set()
    for ns_key in _FLAT_DEAL_NAMESPACE_KEYS:
        raw_ns = src.get(ns_key)
        if raw_ns in (None, ""):
            continue
        if isinstance(raw_ns, bool) or not isinstance(raw_ns, str):
            errors.append("invalid:execution_input:top_level_identity_conflict")
            continue
        norm_ns = raw_ns.strip()
        if norm_ns:
            top_deal_namespaces.add(norm_ns)
    if len(top_deal_namespaces) > 1 or (
        has_top_standard_declaration
        and len(top_deal_namespaces) == 1
        and nested_deal_ns
        and next(iter(top_deal_namespaces)) != nested_deal_ns
    ):
        errors.append("invalid:execution_input:top_level_identity_conflict")

    top_order_namespaces: set[str] = set()
    for ns_key in _FLAT_ORDER_NAMESPACE_KEYS:
        raw_ns = src.get(ns_key)
        if raw_ns in (None, ""):
            continue
        if isinstance(raw_ns, bool) or not isinstance(raw_ns, str):
            errors.append("invalid:execution_input:top_level_economic_conflict")
            continue
        norm_ns = raw_ns.strip()
        if norm_ns:
            top_order_namespaces.add(norm_ns)
    if len(top_order_namespaces) > 1 or (
        len(top_order_namespaces) == 1 and next(iter(top_order_namespaces)) != nested_order_ns
    ):
        errors.append("invalid:execution_input:top_level_economic_conflict")

    order_by_ns, order_alias_conflict = stored_order_identities_by_namespace(src)
    if order_alias_conflict:
        errors.append("invalid:execution_input:top_level_economic_conflict")
    elif nested_order_ns and any(ns != nested_order_ns and vals for ns, vals in order_by_ns.items()):
        errors.append("invalid:execution_input:top_level_economic_conflict")
    elif nested_order_id:
        eff_nested_ns = nested_order_ns or "futu.order"
        if any(val != nested_order_id for val in order_by_ns.get(eff_nested_ns, set())):
            errors.append("invalid:execution_input:top_level_economic_conflict")

    return list(dict.fromkeys(errors))


def _standard_trade_deal(
    src: dict[str, Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
) -> NormalizedTradeDeal:
    nested_raw = src.get("execution_input")
    execution = normalize_execution_input(
        nested_raw if isinstance(nested_raw, Mapping) else src,
        source_payload=src,
    )
    for err in (
        *_standard_account_reference_errors(src, execution),
        *_top_level_standard_execution_errors(src, execution, symbol_aliases=symbol_aliases),
    ):
        if err not in execution["errors"]:
            execution["errors"].append(err)
    account = execution["broker_account_ref"]
    instrument = execution["instrument_ref"]
    nested_raw_symbol = str(instrument.get("symbol") or "").strip().upper()
    canonical_inst_symbol = (
        normalize_symbol_candidate(nested_raw_symbol, symbol_aliases=symbol_aliases)
        or nested_raw_symbol
        or None
    )
    raw_symbol_fields: dict[str, Any] = {}
    for sym_key in (*_FLAT_SYMBOL_KEYS, *_FLAT_OPTION_CODE_KEYS):
        if sym_key in src and src.get(sym_key) not in (None, ""):
            raw_symbol_fields[sym_key] = src.get(sym_key)
    top_inst = src.get("instrument_ref")
    if isinstance(top_inst, Mapping) and top_inst.get("symbol") not in (None, ""):
        raw_symbol_fields["instrument_ref.symbol"] = top_inst.get("symbol")
    if nested_raw_symbol:
        raw_symbol_fields.setdefault("execution_input.instrument_ref.symbol", nested_raw_symbol)
    resolved_symbol_fields = {
        key: normalize_symbol_candidate(value, symbol_aliases=symbol_aliases)
        for key, value in raw_symbol_fields.items()
    }
    configured_aliases = _relevant_configured_symbol_aliases(
        symbol_aliases,
        target_symbols=(canonical_inst_symbol, nested_raw_symbol),
    )
    if (
        not execution["errors"]
        and canonical_inst_symbol
        and nested_raw_symbol
        and canonical_inst_symbol != nested_raw_symbol
    ):
        instrument["symbol"] = canonical_inst_symbol
    split_allocated_qty = (
        _validated_broker_deal_completion_allocation(src, execution)
        if isinstance(nested_raw, Mapping) and not execution["errors"]
        else None
    )
    if split_allocated_qty is not None:
        dto_contracts = normalize_optional_int(split_allocated_qty)
        outer_effect = normalize_position_effect(src.get("position_effect"))
        dto_position_effect = execution["position_effect"] or (
            outer_effect if outer_effect in {"open", "close"} else None
        )
    else:
        dto_contracts = normalize_optional_int(execution["quantity"])
        dto_position_effect = execution["position_effect"]
    return NormalizedTradeDeal(
        broker=account.get("broker_id") or "unknown",
        futu_account_id=account.get("external_account_id"),
        internal_account=account.get("account_label"),
        deal_id=execution["external_execution_id"],
        order_id=execution["external_order_id"],
        symbol=canonical_inst_symbol,
        option_type=instrument.get("option_type"),
        side=execution["side"],
        position_effect=dto_position_effect,
        contracts=dto_contracts,
        price=normalize_optional_float(execution["price"]),
        strike=normalize_optional_float(instrument.get("strike")),
        multiplier=normalize_optional_int(instrument.get("multiplier")),
        multiplier_source="input" if instrument.get("multiplier") is not None else None,
        expiration_ymd=instrument.get("expiration_ymd"),
        currency=execution["currency"],
        trade_time_ms=execution_instant_milliseconds(execution["occurred_at_utc"]),
        raw_payload=dict(src),
        normalization_diagnostics={
            "symbol": {
                "canonical": canonical_inst_symbol,
                "raw_fields": raw_symbol_fields,
                "resolved_fields": resolved_symbol_fields,
                "configured_aliases": configured_aliases,
            },
            "execution_input": {"errors": execution["errors"]},
        },
        asset_type=instrument.get("asset_type"),
        execution_input=execution,
    )


def normalize_trade_deal(
    payload: dict[str, Any] | Any,
    *,
    futu_account_mapping: dict[str, str] | None = None,
    repo_base: Path | None = None,
    runtime_root: str | Path | None = None,
    config_path: str | Path | None = None,
    config: dict[str, Any] | None = None,
    host: str = "127.0.0.1",
    port: int = 11111,
    opend_fetch_config: dict[str, float | int] | None = None,
    allow_opend_refresh: bool = True,
) -> NormalizedTradeDeal:
    src = payload if isinstance(payload, dict) else {}
    symbol_aliases = symbol_aliases_from_config(config)
    if _is_standard_execution(src):
        deal = _standard_trade_deal(src, symbol_aliases=symbol_aliases)
        if futu_account_mapping is not None:
            mapped = resolve_internal_account(deal.futu_account_id, futu_account_mapping)
            if not mapped or (deal.internal_account and deal.internal_account != mapped):
                deal.execution_input["errors"].append("invalid:broker_account_ref:configured_mapping_mismatch")
            else:
                from dataclasses import replace
                deal = replace(deal, internal_account=mapped)
        return deal
    visible_account_fields = extract_visible_account_fields(src)
    futu_account_id = extract_primary_account_id(src)
    option_code_info = _parse_futu_option_code(_pick(src, "code", "stock_code", "symbol"))
    asset_type = _futu_asset_type(src, option_code_info)
    raw_symbol_fields = {
        key: src.get(key)
        for key in _SYMBOL_KEYS
        if key in src and src.get(key) not in (None, "")
    }
    resolved_symbol_fields = {
        key: normalize_symbol_candidate(value, symbol_aliases=symbol_aliases)
        for key, value in raw_symbol_fields.items()
    }
    symbol = pick_first_normalized_symbol(src, *_SYMBOL_KEYS, symbol_aliases=symbol_aliases)
    if symbol is None:
        root_symbol = normalize_symbol_candidate(
            option_code_info.get("option_code_root"),
            symbol_aliases=symbol_aliases,
        )
        if root_symbol:
            symbol = root_symbol

    option_type_raw = _pick(src, "option_type", "put_call", "call_or_put")
    option_type = None
    if option_type_raw not in (None, ""):
        try:
            option_type = normalize_option_type(option_type_raw)
        except Exception:
            option_type = None
    if option_type is None:
        option_type = str(option_code_info.get("option_type") or "").strip() or None

    currency_raw = _pick(src, "currency", "currency_code", "ccy")
    currency = None
    if currency_raw not in (None, ""):
        try:
            currency = normalize_currency(currency_raw)
        except Exception:
            currency = None
    if currency is None:
        fallback_currency = option_code_info.get("currency") or symbol_currency(symbol)
        if fallback_currency not in (None, ""):
            try:
                currency = normalize_currency(fallback_currency)
            except Exception:
                currency = None

    position_effect = normalize_position_effect(
        _pick(src, "position_effect", "position_side", "offset_type", "open_close", "trd_side", "trade_side", "side")
    )
    base = Path(repo_base).resolve() if repo_base is not None else Path(__file__).resolve().parents[3]
    raw_multiplier = _pick(src, "multiplier", "contract_multiplier", "lot_size")
    try:
        multiplier = require_option_multiplier(raw_multiplier)
    except ValueError:
        multiplier = None
    source_multiplier_errors = _source_multiplier_errors(src) if asset_type == "option" else []
    invalid_source_multiplier = bool(source_multiplier_errors)
    if invalid_source_multiplier:
        multiplier = None
    multiplier_source = "payload" if multiplier is not None else None
    multiplier_diagnostics: dict[str, Any] = {}
    if asset_type == "option" and invalid_source_multiplier:
        multiplier_diagnostics = {
            "canonical_symbol": symbol, "selected_source": None,
            "attempted_sources": [{"source": "payload", "status": "invalid"}],
            "message": "source multiplier must be a positive integer",
            "errors": source_multiplier_errors,
        }
    elif asset_type == "option":
        multiplier, multiplier_source, multiplier_diagnostics = resolve_multiplier_with_source_and_diagnostics(
            repo_base=base,
            symbol=symbol,
            multiplier=multiplier,
            runtime_root=runtime_root,
            config_path=config_path,
            allow_opend_refresh=bool(allow_opend_refresh),
            host=host,
            port=port,
            opend_fetch_config=opend_fetch_config,
            config=config,
        )

    strike = normalize_optional_float(_pick(src, "strike", "strike_price"))
    if strike is None and option_code_info.get("strike") is not None:
        strike = float(option_code_info["strike"])
    expiration_ymd = normalize_contract_expiration(_pick(src, "expiration", "expiration_ymd", "expiry", "expiry_date"))
    if expiration_ymd is None:
        expiration_ymd = str(option_code_info.get("expiration_ymd") or "").strip() or None

    execution = _futu_execution_input(
        {**src, "multiplier": multiplier} if raw_multiplier is None and multiplier is not None else src
    )
    explicit_symbol_values = {
        value
        for key, value in resolved_symbol_fields.items()
        if value and key not in _DISPLAY_NAME_SYMBOL_KEYS
    }
    display_symbol_values = {
        value
        for key, value in resolved_symbol_fields.items()
        if value and key in _DISPLAY_NAME_SYMBOL_KEYS
    }
    option_code_symbol = normalize_symbol_candidate(
        option_code_info.get("option_code_root"), symbol_aliases=symbol_aliases
    )
    has_symbol_conflict = False
    if explicit_symbol_values or option_code_symbol:
        if len(explicit_symbol_values) > 1 or (
            option_code_symbol and explicit_symbol_values and explicit_symbol_values != {option_code_symbol}
        ):
            has_symbol_conflict = True
    elif len(display_symbol_values) > 1:
        has_symbol_conflict = True
    if has_symbol_conflict:
        execution["errors"].append("invalid:execution_input:top_level_economic_conflict")
    elif symbol and isinstance(execution.get("instrument_ref"), dict):
        exec_inst_symbol = str(execution["instrument_ref"].get("symbol") or "").strip().upper()
        if (
            exec_inst_symbol
            and exec_inst_symbol != symbol
            and normalize_symbol_candidate(exec_inst_symbol, symbol_aliases=symbol_aliases) == symbol
        ):
            execution["instrument_ref"]["symbol"] = symbol
    _futu_order_by_ns, _futu_order_conflict = stored_order_identities_by_namespace(
        {**src, "execution_input": execution}
    )
    if _futu_order_conflict and "invalid:execution_input:top_level_economic_conflict" not in execution["errors"]:
        execution["errors"].append("invalid:execution_input:top_level_economic_conflict")
    for err in _standard_account_reference_errors(src, execution):
        if err not in execution["errors"]:
            execution["errors"].append(err)

    configured_aliases = _relevant_configured_symbol_aliases(
        symbol_aliases,
        target_symbols=(symbol,),
    )
    return NormalizedTradeDeal(
        broker="富途",
        futu_account_id=futu_account_id,
        internal_account=resolve_internal_account(futu_account_id, futu_account_mapping),
        deal_id=normalize_optional_text(_pick(src, "deal_id", "dealID", "id")),
        order_id=normalize_optional_text(_pick(src, "order_id", "orderID")),
        symbol=symbol,
        option_type=option_type,
        side=normalize_trade_side(_pick(src, "side", "trd_side", "trade_side")),
        position_effect=position_effect,
        contracts=normalize_optional_int(_pick(src, "contracts", "qty", "quantity")),
        price=normalize_optional_float(_pick(src, "price", "execution_price", "dealt_price")),
        strike=strike,
        multiplier=multiplier,
        multiplier_source=multiplier_source,
        expiration_ymd=expiration_ymd,
        currency=currency,
        trade_time_ms=execution_instant_milliseconds(execution["occurred_at_utc"]),
        raw_payload=dict(src),
        visible_account_fields=visible_account_fields,
        account_mapping_keys=sorted(str(key).strip() for key in (futu_account_mapping or {}).keys() if str(key).strip()),
        normalization_diagnostics={
            "symbol": {
                "canonical": symbol,
                "raw_fields": raw_symbol_fields,
                "resolved_fields": resolved_symbol_fields,
                "option_code": option_code_info,
                "configured_aliases": configured_aliases,
            },
            "multiplier_resolution": multiplier_diagnostics,
            "execution_input": {"errors": execution["errors"]},
        },
        asset_type=asset_type,
        execution_input=execution,
    )
