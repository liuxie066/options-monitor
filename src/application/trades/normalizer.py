from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from domain.domain.ledger.position_fields import normalize_option_type
from domain.domain.option_position_identity import normalize_broker, normalize_currency
from domain.domain.trade_execution import (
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
    symbol_currency,
)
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
    if isinstance(raw_nested_exec, Mapping):
        nested_ref = raw_nested_exec.get("broker_account_ref")
        if isinstance(nested_ref, Mapping) and nested_ref is not exec_ref:
            refs.append(nested_ref)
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
        src.get("broker_id"),
        src.get("broker"),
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
        src.get("account_label"),
        src.get("internal_account"),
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
        src.get("external_account_id"),
    ]
    if effective_broker == "富途" or not effective_broker:
        physical_sources.extend(src.get(key) for key in _STANDARD_PHYSICAL_ACCOUNT_KEYS)
    else:
        physical_sources.append(src.get("futu_account_id"))
    physical_ids: set[str] = set()
    for val in physical_sources:
        if _is_invalid_account_scalar(val):
            errors.append("invalid:broker_account_ref.external_account_id:string_required")
            continue
        if val is not None:
            text = str(val).strip()
            if text:
                physical_ids.add(text)

    raw_account_val = src.get("account")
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
        src.get("environment"),
        src.get("trd_env"),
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
        src.get("broker_account_id"),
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


def _is_legal_broker_deal_completion_quantity(
    src: Mapping[str, Any],
    *,
    expected_qty: str | None,
    allocated_qty: str | None,
) -> bool:
    if not expected_qty or not allocated_qty:
        return False
    completion = src.get("broker_deal_completion")
    if not isinstance(completion, Mapping) or not completion:
        return False
    try:
        raw_expected = completion.get("expected_contracts")
        raw_allocated = completion.get("allocated_contracts")
        comp_expected = canonical_decimal(str(raw_expected) if isinstance(raw_expected, float) else raw_expected)
        comp_allocated = canonical_decimal(str(raw_allocated) if isinstance(raw_allocated, float) else raw_allocated)
    except ValueError:
        return False
    if comp_expected != expected_qty or comp_allocated != allocated_qty:
        return False
    alloc_dec = Decimal(allocated_qty)
    exp_dec = Decimal(expected_qty)
    return alloc_dec > 0 and alloc_dec <= exp_dec


def _top_level_standard_execution_errors(
    src: Mapping[str, Any],
    execution: Mapping[str, Any],
) -> list[str]:
    """Reconcile top-level standard execution declarations against nested execution_input."""
    if "execution_input" not in src or src.get("execution_input") is None:
        return []
    nested_raw = src.get("execution_input")
    if nested_raw != {} and not isinstance(nested_raw, Mapping):
        return ["invalid:execution_input:mapping_required"]
    if not isinstance(nested_raw, Mapping):
        return []

    errors: list[str] = []
    has_top_standard_declaration = bool(
        src.get("schema_version") == "trade_execution.v1"
        or isinstance(src.get("instrument_ref"), Mapping)
        or (
            isinstance(src.get("broker_account_ref"), Mapping)
            and any(
                src.get(key) not in (None, "")
                for key in (
                    "price",
                    "quantity",
                    "side",
                    "occurred_at_utc",
                    "currency",
                    "external_execution_id",
                    "external_id_namespace",
                )
            )
        )
    )

    nested_order_ns = str(execution.get("external_order_namespace") or "").strip()
    nested_order_id = str(execution.get("external_order_id") or "").strip()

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
        if top_econ != nested_econ:
            errors.append("invalid:execution_input:top_level_economic_conflict")
        if top_content["associations"] != nested_content["associations"]:
            errors.append("invalid:execution_input:top_level_economic_conflict")
        if (
            top_exec.get("quantity_unit") != execution.get("quantity_unit")
            or top_exec.get("data_type") != execution.get("data_type")
        ):
            errors.append("invalid:execution_input:top_level_economic_conflict")
    else:
        # Plain outer wrapper around execution_input: only reject explicit contradictions.
        top_order_ns = str(src.get("external_order_namespace") or "").strip()
        if top_order_ns and nested_order_ns and top_order_ns != nested_order_ns:
            errors.append("invalid:execution_input:top_level_economic_conflict")
        top_ext_order = str(src.get("external_order_id") or "").strip()
        if top_ext_order and nested_order_id and top_ext_order != nested_order_id:
            errors.append("invalid:execution_input:top_level_economic_conflict")

        for price_key in ("price", "execution_price", "dealt_price"):
            raw_price = src.get(price_key)
            if raw_price in (None, ""):
                continue
            try:
                norm_price = canonical_decimal(str(raw_price) if isinstance(raw_price, float) else raw_price)
            except ValueError:
                errors.append("invalid:execution_input:top_level_economic_conflict")
                continue
            if execution.get("price") is not None and norm_price != execution.get("price"):
                errors.append("invalid:execution_input:top_level_economic_conflict")

        raw_qty = src.get("quantity")
        if raw_qty not in (None, ""):
            try:
                norm_qty = canonical_decimal(str(raw_qty) if isinstance(raw_qty, float) else raw_qty)
            except ValueError:
                errors.append("invalid:execution_input:top_level_economic_conflict")
            else:
                if (
                    execution.get("quantity") is not None
                    and norm_qty != execution.get("quantity")
                    and not _is_legal_broker_deal_completion_quantity(
                        src,
                        expected_qty=execution.get("quantity"),
                        allocated_qty=norm_qty,
                    )
                ):
                    errors.append("invalid:execution_input:top_level_economic_conflict")

        for ccy_key in ("currency", "currency_code", "ccy"):
            raw_ccy = src.get(ccy_key)
            if raw_ccy in (None, ""):
                continue
            try:
                norm_ccy = normalize_currency(raw_ccy)
            except Exception:
                errors.append("invalid:execution_input:top_level_economic_conflict")
                continue
            if execution.get("currency") and norm_ccy != execution.get("currency"):
                errors.append("invalid:execution_input:top_level_economic_conflict")

        for side_key in ("side", "trd_side", "trade_side"):
            raw_side = src.get(side_key)
            if raw_side in (None, ""):
                continue
            norm_side = normalize_trade_side(raw_side)
            if norm_side is None or (execution.get("side") and norm_side != execution.get("side")):
                errors.append("invalid:execution_input:top_level_economic_conflict")

        raw_effect = src.get("position_effect")
        if raw_effect not in (None, ""):
            norm_effect = normalize_position_effect(raw_effect)
            if execution.get("position_effect") and norm_effect != execution.get("position_effect"):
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

    if nested_order_ns in {"", "futu.order"}:
        for alias_key in ("order_id", "orderID"):
            alias_val = str(src.get(alias_key) or "").strip()
            if alias_val and nested_order_id and alias_val != nested_order_id:
                errors.append("invalid:execution_input:top_level_economic_conflict")

    return list(dict.fromkeys(errors))


def _standard_trade_deal(src: dict[str, Any]) -> NormalizedTradeDeal:
    nested_raw = src.get("execution_input")
    execution = normalize_execution_input(
        nested_raw if isinstance(nested_raw, Mapping) else src,
        source_payload=src,
    )
    for err in (
        *_standard_account_reference_errors(src, execution),
        *_top_level_standard_execution_errors(src, execution),
    ):
        if err not in execution["errors"]:
            execution["errors"].append(err)
    account = execution["broker_account_ref"]
    instrument = execution["instrument_ref"]
    return NormalizedTradeDeal(
        broker=account.get("broker_id") or "unknown",
        futu_account_id=account.get("external_account_id"),
        internal_account=account.get("account_label"),
        deal_id=execution["external_execution_id"],
        order_id=execution["external_order_id"],
        symbol=instrument.get("symbol"),
        option_type=instrument.get("option_type"),
        side=execution["side"],
        position_effect=execution["position_effect"],
        contracts=normalize_optional_int(execution["quantity"]),
        price=normalize_optional_float(execution["price"]),
        strike=normalize_optional_float(instrument.get("strike")),
        multiplier=normalize_optional_int(instrument.get("multiplier")),
        multiplier_source="input" if instrument.get("multiplier") is not None else None,
        expiration_ymd=instrument.get("expiration_ymd"),
        currency=execution["currency"],
        trade_time_ms=execution_instant_milliseconds(execution["occurred_at_utc"]),
        raw_payload=dict(src),
        normalization_diagnostics={"execution_input": {"errors": execution["errors"]}},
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
    if _is_standard_execution(src):
        deal = _standard_trade_deal(src)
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
    symbol_aliases = symbol_aliases_from_config(config)
    raw_symbol_fields = {
        key: src.get(key)
        for key in _SYMBOL_KEYS
        if key in src and src.get(key) not in (None, "")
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
    for err in _standard_account_reference_errors(src, execution):
        if err not in execution["errors"]:
            execution["errors"].append(err)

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
                "option_code": option_code_info,
            },
            "multiplier_resolution": multiplier_diagnostics,
            "execution_input": {"errors": execution["errors"]},
        },
        asset_type=asset_type,
        execution_input=execution,
    )
