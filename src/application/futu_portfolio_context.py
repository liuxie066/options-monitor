from __future__ import annotations

from src.application.runtime_paths import resolve_runtime_root
from src.infrastructure.exchange_rates import shared_exchange_rate_cache_path

from concurrent.futures import CancelledError

import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Mapping

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.fetch_source import is_futu_fetch_source, normalize_fetch_source
from src.infrastructure.futu_gateway import (
    build_ready_futu_broker_gateway,
    build_ready_futu_quote_gateway,
)
from src.infrastructure.fetch_control import check_fetch_control
from src.infrastructure.tabular_records import dataframe_records
from src.application.futu_quote_routing import resolve_futu_quote_route
from src.application.futu_option_terms import _enrich_option_contract_terms
from src.application.futu_position_book import evaluation_position_receipt, evidence_digest
from domain.domain.ledger.position_fields import normalize_account
from domain.domain.option_position_identity import normalize_currency
from domain.domain.position_snapshot import (
    POSITION_SNAPSHOT_VERSION,
    normalize_position_snapshot_input,
    position_snapshot_scope_errors,
)
from domain.domain.risk_capacity import SUPPORTED_CASH_CURRENCIES
from domain.domain.source_evidence import build_source_evidence
from domain.domain.symbol_identity import (
    canonical_symbol,
    looks_like_option_contract_label,
    symbol_currency,
    symbol_market,
)
from domain.domain.trade_contract_identity import normalize_contract_expiration
from src.application.opend_normalize import (
    POSITION_ACCOUNT_FIELDS, POSITION_CODE_FIELDS, POSITION_CURRENCY_FIELDS, POSITION_QUANTITY_FIELDS,
    normalize_opend_option_type,
)
from src.application.account_config import resolve_futu_account_ids
from src.infrastructure.exchange_rates import (
    exchange_rate_observation_status,
    get_exchange_rates_or_fetch_latest,
)


_VALID_TRD_ENVS = {"REAL", "SIMULATE"}
_LONG_POSITION_SIDE = "LONG"
_FUTU_CASH_FIELDS_BY_CCY = {
    "HKD": ("hk_cash",),
    "USD": ("us_cash",),
    "CNY": ("cn_cash",),
    "JPY": ("jp_cash",),
    "SGD": ("sg_cash",),
    "AUD": ("au_cash",),
    "CAD": ("ca_cash",),
    "MYR": ("my_cash",),
}
_FUTU_NET_CASH_POWER_FIELDS_BY_CCY = {
    "HKD": ("hkd_net_cash_power",),
    "USD": ("usd_net_cash_power",),
    "CNY": ("cnh_net_cash_power",),
    "JPY": ("jpy_net_cash_power",),
    "SGD": ("sgd_net_cash_power",),
    "AUD": ("aud_net_cash_power",),
    "CAD": ("cad_net_cash_power",),
    "MYR": ("myr_net_cash_power",),
}
_FUTU_FUND_ASSET_FIELDS = ("fund_assets", "mmf_assets", "money_fund_assets")
_FX_NOT_PROVIDED = object()


def _resolve_trd_env(value: Any) -> str:
    raw = str(value or "").strip().upper()
    if not raw:
        raise ValueError(
            "futu trd_env is required; configure REAL or SIMULATE explicitly"
        )
    if raw in _VALID_TRD_ENVS:
        return raw
    raise ValueError(
        f"invalid futu trd_env={value!r}; expected REAL or SIMULATE"
    )


def _row_trd_env(row: Mapping[str, Any]) -> str | None:
    raw = _pick(row, "trd_env", "trdEnv", "trade_env", "tradeEnv")
    if raw in (None, ""):
        return None
    return str(raw).strip().upper()


def _is_long_position(row: Mapping[str, Any]) -> bool:
    side = _pick(row, "position_side", "positionSide", "side")
    if side in (None, ""):
        return True
    return str(side).strip().upper() == _LONG_POSITION_SIDE


def _looks_like_option_code(code: Any) -> bool:
    return looks_like_option_contract_label(code)


def _row_looks_like_option_position(row: Mapping[str, Any]) -> bool:
    for key in ("code", "symbol", "stock_code", "asset_id", "stock_name", "name", "asset_name"):
        if _looks_like_option_code(row.get(key)):
            return True
    return False


def _is_stock_position(row: Mapping[str, Any]) -> bool:
    if _row_looks_like_option_position(row):
        return False
    sec_type = _pick(row, "sec_type", "secType", "security_type")
    if sec_type in (None, ""):
        code = str(_pick(row, "code", "stock_code", "symbol") or "").strip().upper()
        return bool(re.fullmatch(r"US\.[A-Z][A-Z.\-]{0,9}|HK\.\d{4,5}|\d{4,5}\.HK|(?:SH|SZ)\.\d{6}", code))
    return str(sec_type).strip().upper() in {"STOCK", "ETF", "EQUITY"}


def build_futu_position_snapshot(
    *, rows: list[dict[str, Any]], broker_account_ref: Mapping[str, Any],
    markets: list[str], asset_types: list[str], observed_at_utc: str,
    completeness: str = "unknown", filtered: bool = False,
    source_as_of_utc: str | None = None, source_errors: list[str] | None = None,
) -> dict[str, Any]:
    """Map one explicitly scoped OpenD query; costs stay in their source rows."""
    errors = list(source_errors or [])
    mapped: list[dict[str, Any]] = []
    account_id = str(broker_account_ref.get("external_account_id") or "")
    environment = str(broker_account_ref.get("environment") or "").upper()
    for index, row in enumerate(rows):
        row_account = _pick(row, *POSITION_ACCOUNT_FIELDS)
        if row_account is not None and str(row_account) != account_id:
            errors.append(f"position_row_account_mismatch:{index}")
            continue
        if _row_trd_env(row) not in (None, environment):
            errors.append(f"position_row_environment_mismatch:{index}")
            continue
        code = str(_pick(row, *POSITION_CODE_FIELDS) or "").strip().upper()
        sec_type = str(_pick(row, "sec_type", "secType", "security_type") or "").upper()
        asset = "option" if _row_looks_like_option_position(row) or sec_type in {"DRVT", "OPTION"} else "stock" if _is_stock_position(row) else None
        if asset is None:
            errors.append(f"position_asset_type_unknown:{index}")
            continue
        if asset not in asset_types:
            continue
        raw_qty = _pick(row, *POSITION_QUANTITY_FIELDS)
        try:
            quantity = Decimal(str(raw_qty))
            if not quantity.is_finite() or isinstance(raw_qty, bool):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errors.append(f"position_quantity_invalid:{index}")
            continue
        if quantity == 0:
            continue
        symbol = canonical_symbol(_pick(row, "stock_owner", "owner_code", "underlying") or code)
        row_market = str(symbol_market(symbol) or "").upper()
        if row_market and row_market not in [value.upper() for value in markets]:
            continue
        instrument = {
            "asset_type": asset, "symbol": symbol, "market": row_market,
            "currency": _pick(row, *POSITION_CURRENCY_FIELDS) or symbol_currency(symbol),
            "source_code": code, "source_security_type": sec_type or None,
        }
        if asset == "option":
            instrument.update(
                option_type=normalize_opend_option_type(row.get("option_type")),
                strike=str(_pick(row, "option_strike_price", "strike_price")) if _pick(row, "option_strike_price", "strike_price") is not None else None,
                expiration_ymd=normalize_contract_expiration(_pick(row, "strike_time", "expiration_ymd", "expiration")),
                multiplier=next((str(row[name]) for name in ("options_per_contract", "option_contract_multiplier", "option_contract_size", "contract_multiplier", "lot_size", "multiplier") if _to_float(row.get(name)) is not None and float(row[name]) > 0), None),
            )
            if row.get("deliverable") is not None:
                instrument["deliverable"] = row["deliverable"]
        side = str(_pick(row, "position_side", "positionSide", "side") or "").lower()
        if not side:
            side = "short" if quantity < 0 else "long"
        if quantity < 0 and side != "short":
            errors.append(f"position_quantity_side_conflict:{index}")
        sellable = _pick(row, "can_sell_qty", "can_sell_quantity", "sellable_qty")
        if sellable is not None:
            try:
                available = Decimal(str(sellable))
                if available.is_finite():
                    if side == "short" and available < 0:
                        available = available.copy_abs()
                        sellable = format(available, "f")
                    if available > quantity.copy_abs():
                        errors.append(f"position_sellable_quantity_exceeds_position:{index}")
                    if asset == "option" and available != available.to_integral_value():
                        errors.append(f"position_sellable_quantity_not_integer:{index}")
            except (InvalidOperation, ValueError):
                pass  # Preserve invalid input for the standard snapshot validator.
        mapped.append({
            "instrument_ref": instrument, "position_side": side,
            "quantity": format(quantity.copy_abs(), "f"),
            "sellable_quantity": str(sellable) if sellable is not None else None,
            "sellable_quantity_source": "opend.can_sell_qty" if sellable is not None else None,
            "source_row": dict(row),
        })
    content = {
        "schema_version": POSITION_SNAPSHOT_VERSION,
        "source_id": "futu-opend.positions", "broker_account_ref": dict(broker_account_ref),
        "scope": {"markets": markets, "asset_types": asset_types, "filtered": filtered},
        "observed_at_utc": observed_at_utc, "source_as_of_utc": source_as_of_utc,
        "completeness": completeness,
        "quality": {"status": "unavailable" if errors else "ready" if completeness == "complete" else "unknown"},
        "rows": mapped, "errors": errors, "evidence_refs": [],
    }
    content["snapshot_id"] = "opend-" + canonical_sha256({
        **content, "rows": [{key: value for key, value in row.items() if key != "source_row"} for row in mapped],
    })[:24]
    try:
        received_at_ms = int(
            datetime.fromisoformat(observed_at_utc.replace("Z", "+00:00"))
            .astimezone(timezone.utc)
            .timestamp()
            * 1000
        )
    except ValueError:
        received_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    evidence = build_source_evidence(
        source="opend",
        source_id="futu-opend.positions",
        account=str(broker_account_ref.get("account_label") or "") or None,
        data_type="position",
        source_record_identity=content["snapshot_id"],
        payload_version="futu-opend-position.v1",
        content_digest=evidence_digest(rows),
        received_at_ms=received_at_ms,
        original_time=source_as_of_utc or observed_at_utc,
        source_timezone="UTC",
        adapter_version="om.futu-opend-position.v1",
    )
    content["evidence_refs"] = [evidence["evidence_id"]]
    content["source_evidence"] = [evidence]
    normalized = normalize_position_snapshot_input(content)
    if normalized["errors"]:
        normalized["source_payload"] = {"rows": rows}
    return normalized


def _dedup_balance_rows(
    rows: list[dict[str, Any]], *, base_currency: str, account_id: str | None = None, trd_env: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    seen: dict[tuple[str, str, str], Any] = {}
    out: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            errors[f"balance_row_{index + 1}"] = "row_invalid"
            continue
        acc = str(_pick(row, "acc_id", "account_id", "trd_acc_id", "trade_acc_id", "accID") or account_id or "").strip()
        env = _row_trd_env(row) or trd_env or ""
        ccy = _normalize_currency(_pick(row, "currency", "cash_currency", "currency_code", "ccy"), fallback=base_currency)
        components, kind, invalid = _extract_cash_components(row, base_currency=base_currency)
        # Absent components stay absent; an explicit zero is a distinct fact.
        facts = (components, kind, invalid)
        key = (acc, env, ccy)
        if acc and key in seen:
            if seen[key] != facts:
                errors[f"balance_row_{index + 1}"] = "duplicate_balance_conflict"
            continue
        if acc:
            seen[key] = facts
        out.append(dict(row))
    return out, errors


def _rows(data: Any, *, strict: bool = False) -> list[dict[str, Any]]:
    if hasattr(data, "to_dict"):
        try:
            recs = dataframe_records(data)
            if isinstance(recs, list):
                if strict and any(not isinstance(row, dict) for row in recs):
                    raise ValueError("provider response contains malformed rows")
                return [dict(r) for r in recs]
        except Exception:
            if strict:
                raise ValueError("provider response completeness is unknown") from None
    if isinstance(data, list):
        out: list[dict[str, Any]] = []
        for row in data:
            if isinstance(row, dict):
                out.append(dict(row))
            elif strict:
                raise ValueError("provider response contains malformed rows")
        return out
    if isinstance(data, dict):
        return [dict(data)]
    if strict:
        raise ValueError("provider response completeness is unknown")
    return []


def _pick(row: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in row:
            value = row.get(key)
            if value is not None:
                return value
    return None


def _to_float(value: Any) -> float | None:
    try:
        if isinstance(value, bool) or value in (None, "", "-"):
            return None
        number = float(value)
        return number if math.isfinite(number) else None
    except Exception:
        return None


def _extract_average_cost(row: Mapping[str, Any]) -> float | None:
    """Return average acquisition cost, never diluted/economic cost.

    For OpenD securities positions, ``cost_price`` is the diluted cost while
    ``average_cost`` is the average acquisition cost.  OM's ``avg_cost`` field
    is defined as the latter, so missing average cost must remain unavailable
    instead of falling back to ``cost_price`` or ``diluted_cost``.
    """

    return _to_float(_pick(row, "average_cost", "avg_cost"))


def _to_int(value: Any) -> int | None:
    try:
        if isinstance(value, bool) or value in (None, "", "-"):
            return None
        number = Decimal(str(value))
        return int(number) if number.is_finite() else None
    except Exception:
        return None


def _to_futu_acc_id(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"invalid futu account_id={value!r}")
    if isinstance(value, int):
        return value

    raw = str(value or "").strip()
    if not raw:
        raise ValueError(f"invalid futu account_id={value!r}")
    if raw.startswith("-"):
        digits = raw[1:]
    else:
        digits = raw
    if not digits.isdigit():
        raise ValueError(f"invalid futu account_id={value!r}")
    return int(raw)


def _fetch_market_exchange_rate_observation(
    *, cache_path: Path | None = None, write_cache: bool = True,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    check_fetch_control(deadline, cancelled)
    observation = get_exchange_rates_or_fetch_latest(
        cache_path=cache_path or shared_exchange_rate_cache_path(resolve_runtime_root(repo_root=Path(__file__).resolve().parents[2]).runtime_root),
        write_cache=write_cache,
        **({"deadline": deadline, "cancelled": cancelled}
           if deadline is not None or cancelled is not None else {}),
    )
    check_fetch_control(deadline, cancelled)
    return observation


def _runtime_market(cfg: Mapping[str, Any], *, fallback: str) -> str:
    for key in ("_resolved", "_generated"):
        node = cfg.get(key)
        if isinstance(node, Mapping):
            value = str(node.get("market") or "").strip().lower()
            if value:
                return value
    return str(fallback or "").strip().lower() or "unknown"


def _normalize_currency(value: Any, *, fallback: str = "CNY") -> str:
    return normalize_currency(value) or normalize_currency(fallback) or "CNY"


def _normalize_symbol(value: Any) -> str | None:
    return canonical_symbol(value)


def _add_cash_component(
    cash_by_currency: dict[str, float],
    components_by_currency: dict[str, dict[str, float]],
    *,
    currency: str,
    source: str,
    value: float | None,
) -> bool:
    if value is None:
        return False
    ccy = _normalize_currency(currency, fallback="")
    if not ccy:
        return False
    amount = float(value)
    cash_by_currency[ccy] = cash_by_currency.get(ccy, 0.0) + amount
    components = components_by_currency.setdefault(ccy, {})
    components[source] = components.get(source, 0.0) + amount
    return True


def _extract_cash_components(
    row: Mapping[str, Any],
    *,
    base_currency: str,
) -> tuple[list[tuple[str, str, float]], str, dict[str, str]]:
    """Return cash-like components from a Futu accinfo row.

    OpenD still exposes legacy aggregate ``cash``, but that value is ambiguous
    for multi-currency accounts. Only explicit currency cash/fund fields are
    accepted here.
    """
    row_currency = _normalize_currency(
        _pick(row, "currency", "cash_currency", "currency_code", "ccy"),
        fallback=base_currency,
    )
    components: list[tuple[str, str, float]] = []
    unavailable: dict[str, str] = {}

    def append_first_present(
        currency: str,
        source_fields: tuple[str, ...],
    ) -> None:
        selected: tuple[str, float] | None = None
        for field in source_fields:
            raw_value = row.get(field)
            if raw_value is None or (
                isinstance(raw_value, str) and raw_value.strip().upper() in {"", "-", "N/A"}
            ):
                continue
            value = _to_float(raw_value)
            if value is None:
                unavailable[field] = "value_invalid"
            elif selected is None:
                selected = (field, value)
            elif value != selected[1]:
                unavailable[field] = "alias_balance_conflict"
        if selected is not None:
            if currency not in SUPPORTED_CASH_CURRENCIES:
                if selected[1] == 0:
                    return
                unavailable[selected[0]] = "unsupported_cash_currency_nonzero"
            # Canonical alias makes equivalent SDK representations one component.
            components.append((currency, source_fields[0], selected[1]))

    append_first_present(row_currency, _FUTU_FUND_ASSET_FIELDS)

    for currency, fields in _FUTU_CASH_FIELDS_BY_CCY.items():
        append_first_present(currency, fields)

    if components:
        return components, "futu_cash_like_assets", unavailable
    unavailable["cash_components"] = "supported_cash_field_missing"
    return [], "empty", unavailable


def _extract_net_cash_power(row: Mapping[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for currency, fields in _FUTU_NET_CASH_POWER_FIELDS_BY_CCY.items():
        value = _to_float(_pick(row, *fields))
        if value is None:
            continue
        out[_normalize_currency(currency, fallback=currency)] = float(value)
    return out


def infer_futu_portfolio_settings(cfg: Mapping[str, Any] | Any, *, account: str | None = None) -> dict[str, Any]:
    from src.application.broker_identity import infer_futu_broker_settings_offline

    return infer_futu_broker_settings_offline(
        cfg,
        account=account,
        allow_shared_portfolio_in_multi_account=True,
    )


def _filter_rows_for_account_ids(
    rows: list[dict[str, Any]],
    account_ids: set[str],
    *,
    trd_env: str | None = None,
) -> list[dict[str, Any]]:
    if not account_ids:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        row_envs = {
            str(row.get(k) or "").strip().upper()
            for k in ("trd_env", "trdEnv", "trade_env", "tradeEnv", "environment")
            if str(row.get(k) or "").strip()
        }
        if len(row_envs) > 1 or (trd_env and row_envs and any(e != trd_env for e in row_envs)):
            continue
        row_accs = {
            str(row.get(k) or "").strip()
            for k in ("acc_id", "account_id", "futu_account_id", "trade_acc_id", "trd_acc_id", "accID")
            if str(row.get(k) or "").strip()
        }
        if not row_accs:
            out.append(row)
            continue
        if len(row_accs) > 1 or any(a not in account_ids for a in row_accs):
            continue
        out.append(row)
    return out


def _query_rows_for_account_id(
    gateway: Any,
    method_name: str,
    account_id: str,
    *,
    trd_env: str | None = None,
    **query_kwargs: Any,
) -> list[dict[str, Any]]:
    method = getattr(gateway, method_name)
    try:
        kwargs: dict[str, Any] = dict(query_kwargs)
        kwargs["acc_id"] = _to_futu_acc_id(account_id)
        if trd_env:
            kwargs["trd_env"] = trd_env
        return _rows(method(**kwargs), strict=True)
    except (TimeoutError, CancelledError):
        raise
    except Exception as exc:
        raise ValueError(
            f"{method_name} failed for mapped account_id={account_id} via acc_id selector"
        ) from exc


def _query_rows_for_account_ids(
    gateway: Any,
    method_name: str,
    account_ids: set[str],
    *,
    trd_env: str | None = None,
    **query_kwargs: Any,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for account_id in sorted(account_ids):
        rows.extend(
            _query_rows_for_account_id(
                gateway,
                method_name,
                account_id,
                trd_env=trd_env,
                **query_kwargs,
            )
        )
    return rows


def _query_opend_exchange_rate_observation(
    gateway: Any,
    *,
    account_ids: set[str],
    trd_env: str,
    read_exchange_rate: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    return (
        _filter_rows_for_account_ids(
            _query_rows_for_account_ids(
                gateway,
                "get_account_balance",
                account_ids,
                trd_env=trd_env,
                currency="CNH",
                refresh_cache=True,
            ),
            account_ids,
            trd_env=trd_env,
        ),
        _fetch_market_exchange_rate_observation() if read_exchange_rate else None,
    )


def build_futu_portfolio_context(
    *,
    balance_rows: list[dict[str, Any]],
    position_rows: list[dict[str, Any]],
    account: str | None,
    market: str = "富途",
    base_currency: str = "CNY",
    source_observed_at: str | None = None,
    cash_source_observed_at: str | None = None,
    broker_account_identifiers: set[str] | list[str] | tuple[str, ...] = (),
    futu_account_id: str | None = None,
    trd_env: str | None = None,
    capacity_market: str | None = None,
    exchange_rate_observation: Mapping[str, Any] | None = None,
    position_snapshot_input: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    cash_by_currency: dict[str, float] = {}
    cash_native_by_currency: dict[str, float] = {}
    cash_aggregate_by_display_currency: dict[str, dict[str, float]] = {}
    cash_display_currency: str | None = None
    cash_components_by_currency: dict[str, dict[str, float]] = {}
    cash_power_by_currency: dict[str, float] = {}
    cash_balance_unavailable_by_row: dict[str, str] = {}
    cash_source_kinds: set[str] = set()
    stocks_by_symbol: dict[str, dict[str, Any]] = {}
    stock_cost_basis: dict[str, dict[str, float | int]] = {}
    stock_sellability: dict[str, dict[str, int | bool]] = {}
    standard_snapshot = normalize_position_snapshot_input(position_snapshot_input) if position_snapshot_input is not None else None
    if standard_snapshot is not None:
        position_rows = [
            {
                **(dict(row.get("source_row") or {})),
                "code": row["instrument_ref"]["symbol"], "sec_type": "STOCK",
                "qty": row["quantity"], "position_side": row["position_side"].upper(),
                "can_sell_qty": row.get("sellable_quantity"),
                "currency": row["instrument_ref"]["currency"],
            }
            for row in standard_snapshot["rows"]
            if row["instrument_ref"]["asset_type"] == "stock" and row.get("position_side") in {"long", "short"}
        ]

    base_ccy = _normalize_currency(base_currency, fallback="CNY")
    deduped_balance_rows, row_errors = _dedup_balance_rows(
        balance_rows, base_currency=base_ccy, trd_env=trd_env,
        account_id=futu_account_id or (next(iter(broker_account_identifiers)) if len(broker_account_identifiers) == 1 else None),
    )
    cash_balance_unavailable_by_row.update(row_errors)
    for row_index, row in enumerate(deduped_balance_rows, start=1):
        components, source_kind, unavailable = _extract_cash_components(
            row, base_currency=base_ccy
        )
        for field, reason in unavailable.items():
            cash_balance_unavailable_by_row[
                f"balance_row_{row_index}.{field}"
            ] = reason
        if source_kind != "empty":
            cash_source_kinds.add(source_kind)
        for currency, source, amount in components:
            _add_cash_component(
                cash_by_currency,
                cash_components_by_currency,
                currency=currency,
                source=source,
                value=amount,
            )
            if source == _FUTU_FUND_ASSET_FIELDS[0]:
                cash_display_currency = currency
                agg = cash_aggregate_by_display_currency.setdefault(currency, {})
                agg[source] = float(Decimal(str(agg.get(source, 0.0))) + Decimal(str(amount)))
            else:
                cash_native_by_currency[currency] = float(
                    Decimal(str(cash_native_by_currency.get(currency, 0.0))) + Decimal(str(amount))
                )

        for currency, amount in _extract_net_cash_power(row).items():
            cash_power_by_currency[currency] = cash_power_by_currency.get(currency, 0.0) + amount

    if not cash_source_kinds and not cash_balance_unavailable_by_row:
        cash_balance_unavailable_by_row["balance_snapshot"] = (
            "balance_rows_empty"
            if not deduped_balance_rows
            else "supported_cash_field_missing"
        )

    for row in position_rows:
        if not _is_long_position(row):
            continue
        if not _is_stock_position(row):
            continue
        symbol = _normalize_symbol(_pick(row, "code", "symbol", "stock_code", "asset_id"))
        if not symbol:
            continue

        shares = _to_int(_pick(row, "qty", "quantity", "hold_qty", "shares"))
        if shares is None or shares <= 0:
            continue
        can_sell = _to_int(
            _pick(row, "can_sell_qty", "can_sell_quantity", "sellable_qty")
        )

        avg_cost = _extract_average_cost(row)
        currency = _normalize_currency(
            _pick(row, "currency", "currency_code", "ccy"),
            fallback=(symbol_currency(symbol) or base_ccy),
        )
        name = str(_pick(row, "stock_name", "name", "asset_name") or "").strip() or None

        existing = stocks_by_symbol.get(symbol)
        if existing is None:
            known_shares = shares if avg_cost is not None else 0
            unknown_shares = 0 if avg_cost is not None else shares
            stocks_by_symbol[symbol] = {
                "symbol": symbol,
                "name": name,
                "shares": shares,
                "can_sell_qty": can_sell,
                "eligible_underlying_shares": (
                    min(shares, can_sell) if can_sell is not None and can_sell >= 0 else None
                ),
                "avg_cost": avg_cost if unknown_shares == 0 else None,
                "cost_basis_complete": unknown_shares == 0,
                "cost_known_shares": known_shares,
                "cost_unknown_shares": unknown_shares,
                "currency": currency,
                "broker": str(market),
                "account": (normalize_account(account) if account else ""),
                "delivery_asset_type": "ordinary_stock",
                "coverage_allocation_status": "unallocated",
                "stock_lot_id": None,
                "wheel_batch_return_status": "not_calculated_unallocated",
            }
            stock_cost_basis[symbol] = {
                "known_shares": known_shares,
                "unknown_shares": unknown_shares,
                "known_cost_total": float(avg_cost or 0.0) * known_shares,
            }
            stock_sellability[symbol] = {
                "known": can_sell is not None and can_sell >= 0,
                "can_sell_qty": max(0, int(can_sell or 0)),
            }
            continue

        new_shares = int(existing.get("shares") or 0) + shares
        basis = stock_cost_basis[symbol]
        if avg_cost is None:
            basis["unknown_shares"] = int(basis["unknown_shares"]) + shares
        else:
            basis["known_shares"] = int(basis["known_shares"]) + shares
            basis["known_cost_total"] = float(basis["known_cost_total"]) + (float(avg_cost) * shares)
        existing["shares"] = new_shares
        sellability = stock_sellability[symbol]
        if can_sell is None or can_sell < 0:
            sellability["known"] = False
        else:
            sellability["can_sell_qty"] = int(sellability["can_sell_qty"]) + can_sell
        existing["can_sell_qty"] = (
            int(sellability["can_sell_qty"])
            if bool(sellability["known"])
            else None
        )
        existing["eligible_underlying_shares"] = (
            min(new_shares, int(existing["can_sell_qty"]))
            if existing["can_sell_qty"] is not None
            else None
        )
        known_shares = int(basis["known_shares"])
        unknown_shares = int(basis["unknown_shares"])
        existing["cost_known_shares"] = known_shares
        existing["cost_unknown_shares"] = unknown_shares
        existing["cost_basis_complete"] = unknown_shares == 0
        existing["avg_cost"] = (
            float(basis["known_cost_total"]) / float(known_shares)
            if unknown_shares == 0 and known_shares > 0
            else None
        )
        if not existing.get("name") and name:
            existing["name"] = name

    observed_at = str(source_observed_at or datetime.now(timezone.utc).isoformat())
    identifiers = sorted(
        {str(item or "").strip() for item in broker_account_identifiers if str(item or "").strip()}
    )
    physical_id = str(futu_account_id or "").strip()
    if not physical_id and len(identifiers) == 1:
        physical_id = identifiers[0]
    account_norm = normalize_account(account) if account else ""
    authority_status = (
        "available"
        if account_norm and physical_id and len(identifiers) <= 1 and trd_env and capacity_market
        else "unavailable"
    )
    capacity_authority = {
        "schema_version": "physical_account_capacity_authority.v1",
        "status": authority_status,
        "logical_account": account_norm or None,
        "futu_account_id": physical_id or None,
        "trd_env": str(trd_env or "").strip().upper() or None,
        "market": str(capacity_market or "").strip().lower() or None,
        "source_observed_at": observed_at,
        "source": "opend",
    }
    for index, row in enumerate(deduped_balance_rows, start=1):
        row_id = _pick(row, "acc_id", "account_id", "trade_acc_id", "trd_acc_id", "accID")
        if ((row_id is not None and physical_id and str(row_id) != physical_id)
                or _row_trd_env(row) not in (None, capacity_authority["trd_env"])):
            cash_balance_unavailable_by_row[f"balance_row_{index}.identity"] = "identity_mismatch"
    capacity_identity_hash = canonical_sha256(capacity_authority)
    snapshot_errors = position_snapshot_scope_errors(
        standard_snapshot, account_label=account_norm, external_account_id=physical_id,
        environment=str(trd_env or ""), market=str(capacity_market or ""), asset_type="stock",
        now_utc=datetime.now(timezone.utc),
    ) if standard_snapshot is not None else []
    if standard_snapshot is not None:
        standard_snapshot["errors"] = snapshot_errors
    stock_capacity_status = authority_status if not snapshot_errors else "unavailable"
    for stock in stocks_by_symbol.values():
        stock["futu_account_id"] = physical_id or None
        stock["trd_env"] = capacity_authority["trd_env"]
        stock["market"] = str(symbol_market(stock["symbol"]) or "").lower()
        stock["source_observed_at"] = observed_at
        stock["capacity_identity_hash"] = capacity_identity_hash
        stock["capacity_authority_status"] = (
            stock_capacity_status if stock["market"] == capacity_authority["market"] else "unavailable"
        )
        if standard_snapshot is not None:
            stock["position_snapshot_id"] = standard_snapshot["snapshot_id"]
            stock["position_snapshot_errors"] = snapshot_errors
            if stock["capacity_authority_status"] != "available":
                stock["can_sell_qty"] = None
                stock["eligible_underlying_shares"] = None

    fx_payload = (
        dict(exchange_rate_observation)
        if isinstance(exchange_rate_observation, Mapping)
        else None
    )
    fx_status = exchange_rate_observation_status(fx_payload, max_age_hours=24)
    cash_capacity_by_currency = {
        currency: {
            "currency": currency,
            "amount": amount,
            "futu_account_id": physical_id or None,
            "trd_env": capacity_authority["trd_env"],
            "market": capacity_authority["market"],
            "source_observed_at": cash_source_observed_at,
            "capacity_identity_hash": capacity_identity_hash,
            "capacity_authority_status": authority_status,
            "pool_additive_across_candidates": False,
        }
        for currency, amount in sorted(cash_by_currency.items())
    }
    return {
        "as_of_utc": datetime.now(timezone.utc).isoformat(),
        "source_observed_at": observed_at,
        "cash_source_observed_at": cash_source_observed_at,
        # Diagnostic text preserves invalid SDK values without putting NaN/Inf in sealed JSON.
        "cash_source_rows": [
            {str(key): repr(value) for key, value in row.items()} if isinstance(row, Mapping) else repr(row)
            for row in balance_rows
        ],
        "source_account_identifiers": identifiers,
        "capacity_authority": capacity_authority,
        "capacity_identity_hash": capacity_identity_hash,
        "filters": {"broker": str(market), "account": account},
        "cash_by_currency": cash_by_currency,
        "cash_native_by_currency": cash_native_by_currency,
        "cash_native_effective_by_currency": dict(cash_native_by_currency),
        "cash_aggregate_by_display_currency": cash_aggregate_by_display_currency,
        "cash_aggregate_total_by_display_currency": {
            ccy: float(sum((Decimal(str(v)) for v in parts.values()), Decimal("0")))
            for ccy, parts in cash_aggregate_by_display_currency.items()
        },
        "cash_display_currency": cash_display_currency,
        "cash_balance_reliable": not cash_balance_unavailable_by_row,
        "cash_balance_unavailable_by_row": cash_balance_unavailable_by_row,
        "cash_components_by_currency": cash_components_by_currency,
        "cash_capacity_by_currency": cash_capacity_by_currency,
        "cash_source": (
            "mixed" if len(cash_source_kinds) > 1 else next(iter(cash_source_kinds), "empty")
        ),
        "cash_power_by_currency": cash_power_by_currency,
        "cash_power_source": "futu_net_cash_power",
        "stocks_by_symbol": stocks_by_symbol,
        "position_snapshot_input": standard_snapshot,
        "exchange_rates": fx_payload,
        "exchange_rate_status": fx_status,
        "raw_selected_count": len(balance_rows) + len(position_rows),
        "portfolio_source_name": "futu",
    }


def _finite_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
        return parsed if parsed.is_finite() else None
    except (ValueError, InvalidOperation):
        return None


def verified_shared_funding(balance_rows, *, account, account_id, environment, observed_at):
    """Preserve existing confirmed transfers, without making their file a new gate."""
    from src.application.futu_mmf_shared import mmf_shared_configured, read_mmf_shared
    from src.application.futu_mmf_funding import apply_mmf_funding

    if not mmf_shared_configured():
        return None
    try:
        funding = read_mmf_shared(account)
        if funding["status"] != "verified" or not any(_finite_decimal(v) for v in funding["adjustments"].values()):
            return None
        context = build_futu_portfolio_context(
            balance_rows=balance_rows, position_rows=[], account=account,
            cash_source_observed_at=observed_at, futu_account_id=account_id, trd_env=environment,
        )
        apply_mmf_funding(context, funding, account=account, physical_account_id=account_id, environment=environment)
        return funding
    except (ValueError, TypeError, KeyError, RuntimeError, OSError, OverflowError):
        return None


def fetch_futu_daily_cash_flows(
    gateway: Any,
    *,
    physical_account_id: str,
    environment: str,
    clearing_date: str,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> list[dict[str, Any]]:
    """Read and validate one clearing day's Futu cash flows with strict scope checks."""
    from src.application.broker_identity import normalize_broker_environment
    from src.infrastructure.tabular_records import dataframe_records
    from src.ports.errors import PortDataInvalidError

    check_fetch_control(deadline, cancelled)
    expected_acc = str(physical_account_id or "").strip()
    expected_env = normalize_broker_environment(environment)
    day = str(clearing_date or "").strip()
    if not expected_acc or not day:
        raise PortDataInvalidError(
            "physical_account_id and clearing_date are required for cash flows",
            provider="futu",
        )
    controls = {
        k: v
        for k, v in (("deadline", deadline), ("cancelled", cancelled))
        if v is not None
    }
    rows = gateway.get_cash_flows(
        acc_id=expected_acc,
        trd_env=expected_env,
        clearing_date=day,
        **controls,
    )
    if hasattr(rows, "to_dict"):
        rows = dataframe_records(rows)
    if not isinstance(rows, list):
        raise PortDataInvalidError(
            f"cash_flow_invalid_response:{day}:{type(rows).__name__}",
            provider="futu",
        )
    validated: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, Mapping):
            raise PortDataInvalidError(
                f"cash_flow_invalid_row:{day}:{type(item).__name__}",
                provider="futu",
            )
        row = dict(item)
        row_accs = {
            str(row.get(k) or "").strip()
            for k in ("acc_id", "account_id", "futu_account_id")
            if str(row.get(k) or "").strip()
        }
        if row_accs and (len(row_accs) > 1 or any(a != expected_acc for a in row_accs)):
            raise PortDataInvalidError(
                f"cash_flow_scope_conflict:{day}:account_mismatch:{','.join(sorted(row_accs))}",
                provider="futu",
            )
        row_envs = {
            str(row.get(k) or "").strip().upper()
            for k in ("trd_env", "environment")
            if str(row.get(k) or "").strip()
        }
        if row_envs and (len(row_envs) > 1 or any(e != expected_env for e in row_envs)):
            raise PortDataInvalidError(
                f"cash_flow_scope_conflict:{day}:trd_env_mismatch:{','.join(sorted(row_envs))}",
                provider="futu",
            )
        row_day = str(row.get("clearing_date") or "").strip()[:10]
        if row_day and row_day != day:
            raise PortDataInvalidError(
                f"cash_flow_scope_conflict:{day}:clearing_date_mismatch:{row_day}",
                provider="futu",
            )
        validated.append(row)
    return validated


def fetch_futu_fresh_cash_balance(
    gateway: Any,
    *,
    cfg: Mapping[str, Any],
    account: str,
    physical_account_id: str,
    environment: str,
    currency: str = "CNH",
    observed_at: str | None = None,
    require_unmixed_raw: bool = True,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Withdrawal-only fresh Futu balance read with signed pending_asset validation."""
    from src.application.broker_identity import normalize_broker_environment
    from src.application.withdrawal_reserve import pending_cash_component

    check_fetch_control(deadline, cancelled)
    expected_acc = str(physical_account_id or "").strip()
    expected_env = normalize_broker_environment(environment)
    controls = {
        k: v
        for k, v in (("deadline", deadline), ("cancelled", cancelled))
        if v is not None
    }
    raw_rows = _query_rows_for_account_ids(
        gateway,
        "get_account_balance",
        [expected_acc],
        trd_env=expected_env,
        currency=currency,
        refresh_cache=True,
        **controls,
    )
    if not isinstance(raw_rows, list):
        raise ValueError("current funds unavailable")
    raw_row_count = len(raw_rows)
    def _validate_balance_row_identity(row: Mapping[str, Any]) -> None:
        row_accs = {
            str(row.get(k) or "").strip()
            for k in ("acc_id", "account_id", "futu_account_id", "trade_acc_id", "trd_acc_id", "accID")
            if str(row.get(k) or "").strip()
        }
        if row_accs and (len(row_accs) > 1 or any(a != expected_acc for a in row_accs)):
            raise ValueError("current funds account mismatch")
        row_envs = {
            str(row.get(k) or "").strip().upper()
            for k in ("trd_env", "trdEnv", "trade_env", "tradeEnv", "environment")
            if str(row.get(k) or "").strip()
        }
        if row_envs and (len(row_envs) > 1 or any(e != expected_env for e in row_envs)):
            raise ValueError("current funds environment mismatch")

    if require_unmixed_raw:
        if raw_row_count != 1:
            raise ValueError("current funds unavailable")
        sole = raw_rows[0]
        if not isinstance(sole, Mapping):
            raise ValueError("current funds unavailable")
        _validate_balance_row_identity(sole)
    filtered = _filter_rows_for_account_ids(raw_rows, {expected_acc}, trd_env=expected_env)
    if len(filtered) != 1:
        raise ValueError("withdrawal funds snapshot unavailable")
    _validate_balance_row_identity(filtered[0])
    effective_observed_at = observed_at or datetime.now(timezone.utc).isoformat()
    pending_value = pending_cash_component(filtered)
    context = build_futu_portfolio_context(
        balance_rows=filtered,
        position_rows=[],
        account=account,
        cash_source_observed_at=effective_observed_at,
        futu_account_id=expected_acc,
        broker_account_identifiers=[expected_acc],
        trd_env=expected_env,
        capacity_market=str((cfg.get("_resolved") or {}).get("market", "us"))
        if isinstance(cfg.get("_resolved"), Mapping)
        else "us",
    )
    return {
        "balance_rows": filtered,
        "raw_row_count": raw_row_count,
        "cash_source_observed_at": effective_observed_at,
        "pending_asset": pending_value,
        "portfolio_context": context,
        "cash_balance_reliable": context.get("cash_balance_reliable") is True,
    }


class _FutuWithdrawalPortfolioPort:
    """Narrow non-owning BrokerPortfolioPort view over an already-ready Futu gateway."""

    broker_id = "futu"

    def __init__(self, gateway: Any) -> None:
        self._gateway = gateway

    def fetch_daily_cash_flows(
        self,
        *,
        physical_account_id: str,
        environment: str,
        clearing_date: str,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        return fetch_futu_daily_cash_flows(
            self._gateway,
            physical_account_id=physical_account_id,
            environment=environment,
            clearing_date=clearing_date,
            deadline=deadline,
            cancelled=cancelled,
        )

    def fetch_fresh_cash_balance(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str,
        physical_account_id: str,
        environment: str,
        currency: str = "CNH",
        observed_at: str | None = None,
        require_unmixed_raw: bool = True,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Mapping[str, Any]:
        return fetch_futu_fresh_cash_balance(
            self._gateway,
            cfg=cfg,
            account=account,
            physical_account_id=physical_account_id,
            environment=environment,
            currency=currency,
            observed_at=observed_at,
            require_unmixed_raw=require_unmixed_raw,
            deadline=deadline,
            cancelled=cancelled,
        )


def fetch_futu_portfolio_context(
    *,
    cfg: Mapping[str, Any] | Any,
    account: str | None,
    market: str = "富途",
    base_currency: str = "CNY",
    include_options: bool = False,
    exchange_rate_observation: Mapping[str, Any] | None | object = _FX_NOT_PROVIDED,
    exchange_rate_cache_path: Path | None = None,
    write_cache: bool = True,
    persist_withdrawals: bool | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    check_fetch_control(deadline, cancelled)
    controls = ({"deadline": deadline, "cancelled": cancelled}
                if deadline is not None or cancelled is not None else {})
    if not account:
        raise ValueError("futu portfolio context requires account")

    settings = infer_futu_portfolio_settings(cfg, account=account)
    host = settings.get("host")
    port = settings.get("port")
    if not host or not port:
        raise ValueError("futu portfolio settings missing host/port")
    trd_env = _resolve_trd_env(settings.get("trd_env"))

    account_ids = set(resolve_futu_account_ids(cfg, account=account))
    if not account_ids:
        raise ValueError(f"no futu account_id for account={account}")
    if len(account_ids) != 1:
        raise ValueError(
            f"futu portfolio context requires exactly one physical account_id for account={account}"
        )
    physical_account_id = next(iter(account_ids))

    gateway = build_ready_futu_broker_gateway(
        host=str(host),
        port=int(port),
        expected_account_ids=account_ids,
        trd_env=trd_env,
        is_option_chain_cache_enabled=False,
        **controls,
    )
    position_errors: list[str] = []
    try:
        check_fetch_control(deadline, cancelled)
        balance_rows = _query_rows_for_account_ids(
            gateway, "get_account_balance", account_ids, trd_env=trd_env,
            currency="CNH", refresh_cache=True, **controls,
        )
        from src.application.withdrawal_reserve import observe as observe_withdrawals

        portfolio_port = _FutuWithdrawalPortfolioPort(gateway)
        balance_count = len(balance_rows)
        balance_rows = _filter_rows_for_account_ids(balance_rows, account_ids, trd_env=trd_env)
        cash_observed_at = datetime.now(timezone.utc).isoformat()

        def refresh_withdrawal_funds():
            nonlocal balance_rows, balance_count, cash_observed_at
            fresh = portfolio_port.fetch_fresh_cash_balance(
                cfg=cfg,
                account=account,
                physical_account_id=str(physical_account_id),
                environment=trd_env,
                currency="CNH",
                require_unmixed_raw=False,
                **controls,
            )
            balance_rows = list(fresh["balance_rows"])
            balance_count = int(fresh.get("raw_row_count", len(balance_rows)))
            cash_observed_at = str(fresh["cash_source_observed_at"])
            return fresh.get("cash_balance_reliable") is True

        withdrawal_summary = observe_withdrawals(
            cfg=cfg, account=account, account_id=physical_account_id,
            environment=trd_env, gateway=portfolio_port, controls=controls, persist=write_cache if persist_withdrawals is None else persist_withdrawals,
            funds_usable=len(balance_rows) == 1, refresh_funds=refresh_withdrawal_funds,
        )
        check_fetch_control(deadline, cancelled)
        if exchange_rate_observation is _FX_NOT_PROVIDED:
            try:
                exchange_rate_observation = _fetch_market_exchange_rate_observation(
                    cache_path=exchange_rate_cache_path, write_cache=write_cache,
                    **controls,
                )
            except (TimeoutError, CancelledError):
                raise
            except Exception:
                check_fetch_control(deadline, cancelled)
                exchange_rate_observation = None
        check_fetch_control(deadline, cancelled)
        try:
            position_rows = _query_rows_for_account_ids(
                gateway, "get_positions", account_ids, trd_env=trd_env,
                refresh_cache=True, **controls,
            )
        except (TimeoutError, CancelledError):
            raise
        except Exception:
            check_fetch_control(deadline, cancelled)
            position_rows = []
            position_errors.append("position_query_failed")
        check_fetch_control(deadline, cancelled)
        source_observed_at = datetime.now(timezone.utc).isoformat()
    finally:
        gateway.close()
    check_fetch_control(deadline, cancelled)

    balance_rows = _filter_rows_for_account_ids(balance_rows, account_ids, trd_env=trd_env)
    response_count = len(position_rows)
    position_rows = _filter_rows_for_account_ids(position_rows, account_ids, trd_env=trd_env)
    if include_options and not position_errors:
        option_indexes = [index for index, row in enumerate(position_rows) if _row_looks_like_option_position(row)]
        if option_indexes:
            try:
                route = resolve_futu_quote_route(cfg, market=_runtime_market(cfg, fallback=base_currency))
                if not route.ok:
                    raise ValueError("Futu option terms quote route unavailable")
                quotes = build_ready_futu_quote_gateway(
                    host=str(route.host), port=int(route.port),
                    is_option_chain_cache_enabled=False, **controls)
                try:
                    check_fetch_control(deadline, cancelled)
                    enriched = _enrich_option_contract_terms(quotes, [position_rows[index] for index in option_indexes])
                    check_fetch_control(deadline, cancelled)
                finally:
                    quotes.close()
                for index, row in zip(option_indexes, enriched, strict=True):
                    position_rows[index] = row
            except (TimeoutError, CancelledError):
                raise
            except Exception:
                check_fetch_control(deadline, cancelled)
                position_errors.append("position_option_terms_failed")
    check_fetch_control(deadline, cancelled)
    capacity_market = _runtime_market(cfg, fallback=base_currency)
    snapshot_input = build_futu_position_snapshot(
        rows=position_rows,
        broker_account_ref={
            "broker_account_id": f"futu:{trd_env}:{physical_account_id}", "broker_id": "futu",
            "external_account_id": physical_account_id, "environment": trd_env,
            "account_label": account,
        },
        markets=sorted({"US", "HK", capacity_market.upper()} | {str(symbol_market(_pick(row, "code", "symbol", "stock_code")) or "").upper() for row in position_rows} - {""}),
        asset_types=["stock", "option"] if include_options else ["stock"], observed_at_utc=source_observed_at,
        completeness="partial" if position_errors else "complete", source_errors=position_errors,
    )
    context = build_futu_portfolio_context(
        balance_rows=balance_rows,
        position_rows=position_rows,
        account=account,
        market=market,
        base_currency=base_currency,
        source_observed_at=source_observed_at,
        cash_source_observed_at=cash_observed_at,
        broker_account_identifiers=account_ids,
        futu_account_id=physical_account_id,
        trd_env=trd_env,
        capacity_market=capacity_market,
        exchange_rate_observation=exchange_rate_observation,
        position_snapshot_input=snapshot_input,
    )
    from src.application.withdrawal_reserve import apply as apply_withdrawals

    if trd_env == "REAL" and not include_options:
        context["evaluation_position_receipt"] = evaluation_position_receipt(
            position_rows, external=physical_account_id, snapshot=snapshot_input,
            complete=not position_errors and len(position_rows) == response_count,
        )
        # Bind the final balance response before any withdrawal adjustments.
        # A filtered multi-account response cannot certify a single-account ceiling.
        context["evaluation_position_receipt"]["balance"] = {
            "complete": balance_count == len(balance_rows) == 1,
            "observed_at": cash_observed_at,
            "response_sha256": evidence_digest(context["cash_source_rows"]),
        }
        # The portfolio v1 normalizer intentionally omits version extensions.
        context["evaluation_position_receipt"].update(
            {k: snapshot_input[k] for k in ("revision", "withdrawn", "revoked") if k in snapshot_input}
        )
    apply_withdrawals(context, withdrawal_summary, balance_rows)
    check_fetch_control(deadline, cancelled)
    return context
