"""Sell-put cash labeling helpers.

Extracted from pipeline_symbol.py (Stage 3): keep per-symbol orchestration smaller.

This module is intentionally small and side-effect free except writing to the labeled CSV.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pandas as pd

from domain.domain.cash_occupancy import classify_cash_secured_availability
from domain.domain.cash_secured_utils import (
    cash_secured_unavailable_for_cash_snapshot,
    cash_secured_symbol_by_ccy,
    normalize_cash_secured_by_symbol_by_ccy,
    normalize_cash_secured_total_by_ccy,
)
from domain.domain.portfolio_assignment_scenario import normalize_scan_currency
from domain.domain.trade_contract_identity import require_option_multiplier
from domain.domain import strategy_core
from domain.domain.risk_capacity import (
    SellPutEffectiveCash,
    broker_capacity_binding,
    exact_put_contract_requirement,
    exact_whole_contracts_affordable,
    normalize_cross_currency_fx_haircut_pct,
    split_layered_cash_for_capacity,
)
from src.infrastructure.exchange_rates import CurrencyConverter
from src.application.portfolio_context_service import cash_snapshot_is_usable
from src.application.cash_totals import sum_by_currency_to_cny

log = logging.getLogger(__name__)


def _option_multiplier(value: Any) -> int | None:
    try:
        return require_option_multiplier(value)
    except (TypeError, ValueError):
        return None


def sell_put_cash_context_unavailable_reason(
    option_ctx: dict[str, Any] | None,
    portfolio_ctx: dict[str, Any] | None,
    *,
    runtime_root: str | Path | None = None,
) -> str:
    from src.application.assignment_cash_reserve_bridge import (
        log_cash_position_snapshot_mismatch,
        verify_current_futu_reserves_readonly,
    )
    from src.application.portfolio_context_service import (
        assignment_cash_reserve_is_usable,
        withdrawal_reserve_is_usable,
    )

    if not isinstance(portfolio_ctx, dict) or not cash_snapshot_is_usable(portfolio_ctx):
        return "broker_cash_snapshot_unavailable"
    if not withdrawal_reserve_is_usable(portfolio_ctx):
        return "withdrawal_reserve_unavailable"
    if not assignment_cash_reserve_is_usable(portfolio_ctx):
        return "assignment_cash_reserve_unavailable"
    if portfolio_ctx.get("portfolio_source_name") == "futu":
        bound_root = portfolio_ctx.get("reserve_runtime_root")
        effective_root = runtime_root if runtime_root is not None else bound_root
        if effective_root is not None:
            acct = str(
                (portfolio_ctx.get("filters") or {}).get("account")
                or portfolio_ctx.get("portfolio_source_account")
                or ""
            ).strip().lower()
            decision_fp = (
                option_ctx.get("decision_state_fingerprint")
                if isinstance(option_ctx, dict)
                else None
            )
            if acct:
                try:
                    verify_current_futu_reserves_readonly(
                        account=acct,
                        context=portfolio_ctx,
                        runtime_root=effective_root,
                        decision_state_fingerprint=decision_fp,
                    )
                except Exception as exc:
                    log_cash_position_snapshot_mismatch(
                        log,
                        consumer="sell_put_cash",
                        account=acct,
                        exc=exc,
                        expected_fp=decision_fp,
                    )
                    return "cash_position_snapshot_mismatch"
    if not isinstance(option_ctx, dict):
        return "option_positions_cash_secured_context_unavailable"
    context_status = str(option_ctx.get("context_status") or "").strip().lower()
    if context_status and context_status != "available":
        return "option_positions_cash_secured_context_unavailable"
    unavailable = cash_secured_unavailable_for_cash_snapshot(option_ctx, portfolio_ctx)
    if unavailable is not None and not isinstance(unavailable, dict):
        return "option_positions_cash_secured_context_unavailable"
    if isinstance(unavailable, dict) and unavailable:
        return ";".join(
            f"{str(sym)}:{str(reason)}"
            for sym, reason in sorted(
                unavailable.items(),
                key=lambda item: str(item[0]),
            )
        )
    if not isinstance(option_ctx.get("cash_secured_by_symbol_by_ccy"), dict):
        return "option_positions_cash_secured_context_unavailable"
    return ""


_GLOBAL_CASH_CONTEXT_REASONS = frozenset(
    {
        "broker_cash_snapshot_unavailable",
        "withdrawal_reserve_unavailable",
        "assignment_cash_reserve_unavailable",
        "cash_position_snapshot_mismatch",
        "option_positions_cash_secured_context_unavailable",
    }
)


def _partial_isolation_for_cash_context(
    unavailable_reason: str,
    option_ctx: dict[str, Any] | None,
    portfolio_ctx: dict[str, Any] | None,
) -> tuple[str, tuple[str, ...], dict[str, dict[str, str]]]:
    if not unavailable_reason or unavailable_reason in _GLOBAL_CASH_CONTEXT_REASONS:
        return unavailable_reason, (), {}
    if not isinstance(option_ctx, dict) or not isinstance(
        option_ctx.get("cash_secured_by_symbol_by_ccy"), dict
    ):
        return unavailable_reason, (), {}
    availability = classify_cash_secured_availability(
        option_ctx,
        portfolio_ctx=portfolio_ctx,
    )
    if availability.scope_status == "partial" and availability.blocked_currencies:
        return "", availability.blocked_currencies, availability.blocked_symbols_by_ccy
    return unavailable_reason, (), {}


def sell_put_opening_capacity_inputs(
    *, symbol: str, strike: Any, multiplier: Any, currency: Any,
    portfolio_ctx: dict[str, Any] | None, exchange_rate_converter: CurrencyConverter,
) -> dict[str, Any]:
    """Compatibility projection of the core capacity result."""
    capacity = sell_put_opening_capacity(
        symbol=symbol, strike=strike, multiplier=multiplier, currency=currency,
        portfolio_ctx=portfolio_ctx, exchange_rate_converter=exchange_rate_converter,
    )
    return {key: value for key, value in capacity.items() if key.startswith("put_cash_")}


def _effective_sell_put_secured_and_blocked(
    option_ctx: dict[str, Any] | None,
    portfolio_ctx: dict[str, Any] | None,
    blocked_currencies: tuple[str, ...],
) -> tuple[dict[str, dict[str, float]], dict[str, float], tuple[str, ...]]:
    """Shared Bucket 1+2+3 collateral and blocked-currency projection for scalar & batch sell-put."""
    from decimal import Decimal

    norm_by_ccy = normalize_cash_secured_by_symbol_by_ccy(option_ctx)
    total_by_ccy = dict(
        normalize_cash_secured_total_by_ccy(
            option_ctx,
            by_symbol_by_ccy=norm_by_ccy,
        )
    )
    merged_blocked = set(blocked_currencies)
    asgn_reserve = (
        portfolio_ctx.get("assignment_cash_reserve")
        if isinstance(portfolio_ctx, dict)
        else None
    )
    if isinstance(asgn_reserve, dict) and asgn_reserve.get("status") == "available":
        for ccy, amt in (asgn_reserve.get("reserved_by_currency") or {}).items():
            ccy_norm = str(ccy or "").strip().upper()
            if ccy_norm:
                total_by_ccy[ccy_norm] = float(
                    Decimal(str(total_by_ccy.get(ccy_norm, 0.0))) + Decimal(str(amt))
                )
        for ccy in asgn_reserve.get("blocked_currencies") or []:
            ccy_norm = str(ccy or "").strip().upper()
            if ccy_norm:
                merged_blocked.add(ccy_norm)
    return norm_by_ccy, total_by_ccy, tuple(sorted(merged_blocked))


def sell_put_opening_capacity(
    *,
    symbol: str,
    strike: Any,
    multiplier: Any,
    currency: Any,
    portfolio_ctx: dict[str, Any] | None,
    exchange_rate_converter: CurrencyConverter,
    runtime_root: str | Path | None = None,
) -> dict[str, Any]:
    """Return gross assignment requirement and effective native cash headroom."""

    req_dec = exact_put_contract_requirement(strike, multiplier)
    if req_dec is None:
        return {
            "put_cash_capacity_available": False,
            "put_cash_capacity_reason": "assignment_requirement_invalid",
        }
    required_float = float(req_dec)
    if not isinstance(portfolio_ctx, dict):
        return {
            "put_cash_capacity_available": False,
            "put_cash_capacity_reason": "assignment_requirement_or_portfolio_context_invalid",
        }

    option_ctx = portfolio_ctx.get("option_ctx")
    raw_unavailable_reason = sell_put_cash_context_unavailable_reason(
        option_ctx if isinstance(option_ctx, dict) else None,
        portfolio_ctx,
        runtime_root=runtime_root,
    )
    cash_secured_unavailable_reason, blocked_currencies, blocked_symbols_by_ccy = (
        _partial_isolation_for_cash_context(
            raw_unavailable_reason,
            option_ctx if isinstance(option_ctx, dict) else None,
            portfolio_ctx,
        )
    )
    if cash_secured_unavailable_reason:
        return {
            "put_cash_required": required_float,
            "put_cash_free": None,
            "put_cash_capacity_available": False,
            "put_cash_capacity_reason": cash_secured_unavailable_reason,
        }

    try:
        _normalized_by_ccy, total_by_ccy, blocked_currencies = (
            _effective_sell_put_secured_and_blocked(
                option_ctx,
                portfolio_ctx,
                blocked_currencies,
            )
        )
        cash_by_ccy, aggregate_cash = split_layered_cash_for_capacity(portfolio_ctx)
        if cash_by_ccy is None and aggregate_cash is None:
            return {
                "put_cash_capacity_available": False,
                "put_cash_capacity_reason": "cash_by_currency_missing",
            }
        native_currency = normalize_scan_currency(currency)
        if native_currency in blocked_currencies:
            sym_map = blocked_symbols_by_ccy.get(native_currency) or {}
            scoped_reason = (
                ";".join(f"{sym}:{r}" for sym, r in sorted(sym_map.items()))
                or f"cash_secured_currency_unavailable:{native_currency}"
            )
            return {
                "put_cash_required": required_float,
                "put_cash_free": None,
                "put_cash_capacity_available": False,
                "put_cash_capacity_reason": scoped_reason,
            }
        haircut_pct = normalize_cross_currency_fx_haircut_pct(
            portfolio_ctx.get("cross_currency_fx_haircut_pct")
        )
        return strategy_core.calculate_capacity(
            {"strike": strike, "multiplier": multiplier, "currency": native_currency},
            mode="put", exchange_rate_converter=exchange_rate_converter,
            capacity_inputs=strategy_core.PutCapacityInputs(
                tuple((cash_by_ccy or {}).items()),
                tuple(total_by_ccy.items()),
                portfolio_ctx.get("_sell_put_fx_status"),
                cross_currency_fx_haircut_pct=haircut_pct,
                blocked_currencies=blocked_currencies,
                aggregate_cash_by_currency=(
                    tuple(aggregate_cash.items()) if aggregate_cash is not None else None
                ),
            ),
        )
    except (TypeError, ValueError):
        return {
            "put_cash_capacity_available": False,
            "put_cash_capacity_reason": "cash_capacity_inputs_invalid",
        }



def enrich_sell_put_candidates_with_cash(
    *,
    df_labeled: pd.DataFrame,
    symbol: str,
    portfolio_ctx: dict | None,
    exchange_rate_converter: CurrencyConverter,
    demo_capacity: bool = False,
    runtime_root: str | Path | None = None,
) -> pd.DataFrame:
    """Add cash secured usage / cash available / cash required columns."""

    df_sp_lab = df_labeled
    if df_sp_lab is None or df_sp_lab.empty:
        return df_sp_lab

    if demo_capacity:
        out = df_sp_lab.copy()
        strike = pd.to_numeric(
            out["strike"] if "strike" in out else pd.Series(index=out.index, dtype=float),
            errors="coerce",
        )
        multiplier = (
            out["multiplier"].map(_option_multiplier)
            if "multiplier" in out
            else pd.Series(index=out.index, dtype=float)
        )
        required = strike * multiplier
        valid = strike.gt(0) & multiplier.gt(0)
        out["cash_required_native"] = required.where(valid, pd.NA)
        out["cash_free_effective_native"] = required.where(valid, pd.NA)
        out["cash_available_effective_native"] = required.where(valid, pd.NA)
        out["cash_native_currency"] = out.get("currency", pd.NA)
        out["cash_capacity_basis"] = "demo_scenario"
        out["capacity_source"] = "demo_scenario"
        contracts = valid.astype(int).tolist()
        currencies = out["currency"] if "currency" in out else [None] * len(out)
        for idx, (is_valid, currency, price, multiple, collateral) in enumerate(
            zip(valid, currencies, strike, multiplier, required)
        ):
            if not is_valid:
                continue
            # Demo supplies a synthetic pool with exactly one contract's collateral.
            native = normalize_scan_currency(currency) or "CNY"
            capacity = strategy_core.calculate_capacity(
                {"strike": price, "multiplier": multiple, "currency": native},
                mode="put", exchange_rate_converter=exchange_rate_converter,
                capacity_inputs=strategy_core.PutCapacityInputs(((native, collateral),)),
            )
            contracts[idx] = capacity["max_new_contracts"]
        out["max_new_contracts"] = contracts
        out["cash_pool_additive_across_candidates"] = False
        out["cash_secured_used_usd_total"] = 0.0
        out["cash_secured_used_usd_symbol"] = 0.0
        out["cash_secured_used_usd"] = 0.0
        out["cash_secured_used_cny_total"] = 0.0
        out["cash_secured_used_cny_symbol"] = 0.0
        out["cash_secured_used_cny"] = 0.0
        out["cash_requirement_unavailable_reason"] = pd.NA
        out.loc[~valid, "cash_requirement_unavailable_reason"] = (
            "assignment_requirement_invalid"
        )
        return out

    if not portfolio_ctx:
        return df_sp_lab

    option_ctx: dict[str, Any] | None = None
    try:
        option_ctx = portfolio_ctx.get('option_ctx') if isinstance(portfolio_ctx, dict) else None
    except Exception as e:
        log.warning("sell_put_cash: failed to read option_ctx: %s", e)
        option_ctx = None

    used_symbol_usd = 0.0
    used_total_usd = 0.0
    used_total_cny = None
    used_symbol_cny = None
    raw_unavailable_reason = sell_put_cash_context_unavailable_reason(
        option_ctx,
        portfolio_ctx,
        runtime_root=runtime_root,
    )
    cash_secured_unavailable_reason, blocked_currencies, blocked_symbols_by_ccy = (
        _partial_isolation_for_cash_context(
            raw_unavailable_reason,
            option_ctx,
            portfolio_ctx,
        )
    )
    total_by_ccy_norm: dict[str, float] = {}
    collateral_error: Exception | None = None
    cny_rates = {
        "usdcny_exchange_rate": exchange_rate_converter.native_to_cny(1, native_ccy="USD"),
        "cny_per_hkd_exchange_rate": exchange_rate_converter.native_to_cny(1, native_ccy="HKD"),
    }

    if cash_secured_unavailable_reason:
        log.warning(
            "sell_put_cash: cash_secured unavailable; fail-closed cash gating: %s",
            cash_secured_unavailable_reason,
        )
    if option_ctx and not cash_secured_unavailable_reason:
        collateral_ready = False
        try:
            norm_by_ccy, total_by_ccy_norm, blocked_currencies = (
                _effective_sell_put_secured_and_blocked(
                    option_ctx,
                    portfolio_ctx,
                    blocked_currencies,
                )
            )
            collateral_ready = True
            sym_used_by_ccy = cash_secured_symbol_by_ccy(option_ctx, symbol, by_symbol_by_ccy=norm_by_ccy)

            partial_isolated = bool(blocked_currencies)
            usd_blocked = "USD" in blocked_currencies
            if not usd_blocked:
                used_symbol_usd = float((sym_used_by_ccy or {}).get('USD') or 0.0)
                used_total_usd = float(total_by_ccy_norm.get('USD') or 0.0)
            if not partial_isolated:
                used_total_cny = sum_by_currency_to_cny(total_by_ccy_norm, **cny_rates)
                used_symbol_cny = sum_by_currency_to_cny(sym_used_by_ccy, **cny_rates)
        except Exception as e:
            if not collateral_ready:
                collateral_error = e
            log.warning("sell_put_cash: cash_secured calc failed for %s: %s", symbol, e)
            used_symbol_usd = 0.0
            used_total_usd = 0.0
            used_total_cny = None
            used_symbol_cny = None
    partial_isolated = bool(blocked_currencies)
    usd_blocked = "USD" in blocked_currencies

    cash_avail = None
    cash_avail_cny = None
    cash_free_cny = None
    cash_avail_total_cny = None
    cash_free_total_cny = None
    try:
        cash_usable = isinstance(portfolio_ctx, dict) and cash_snapshot_is_usable(portfolio_ctx)
        cash_by_ccy = (portfolio_ctx.get('cash_by_currency') or {}) if cash_usable else {}
        v = cash_by_ccy.get('USD')
        cash_avail = float(v) if v is not None else None

        cny = cash_by_ccy.get('CNY')
        cash_avail_cny = float(cny) if cny is not None else None
        if cash_usable and not partial_isolated:
            cash_avail_total_cny = sum_by_currency_to_cny(cash_by_ccy, **cny_rates)

        if cash_avail_cny is not None and not partial_isolated:
            cash_free_cny = (cash_avail_cny - used_total_cny) if used_total_cny is not None else None

        if cash_avail_total_cny is not None and used_total_cny is not None and not partial_isolated:
            cash_free_total_cny = cash_avail_total_cny - used_total_cny
    except Exception as e:
        log.warning("sell_put_cash: cash_available calc failed: %s", e)
        cash_avail = None
        cash_avail_total_cny = None
        cash_free_total_cny = None

    df_sp_lab['cash_secured_used_usd_total'] = pd.NA if usd_blocked else used_total_usd
    df_sp_lab['cash_secured_used_usd_symbol'] = pd.NA if usd_blocked else used_symbol_usd
    df_sp_lab['cash_secured_used_usd'] = pd.NA if usd_blocked else used_total_usd

    if used_total_cny is not None and not partial_isolated:
        df_sp_lab['cash_secured_used_cny_total'] = float(used_total_cny)
    else:
        df_sp_lab['cash_secured_used_cny_total'] = pd.NA
    if used_symbol_cny is not None and not partial_isolated:
        df_sp_lab['cash_secured_used_cny_symbol'] = float(used_symbol_cny)
    else:
        df_sp_lab['cash_secured_used_cny_symbol'] = pd.NA
    df_sp_lab['cash_secured_used_cny'] = df_sp_lab['cash_secured_used_cny_total']

    if cash_avail is not None:
        df_sp_lab['cash_available_usd'] = cash_avail
        df_sp_lab['cash_available_usd_est'] = pd.NA
        df_sp_lab['cash_free_usd'] = pd.NA if usd_blocked else (cash_avail - used_total_usd)
        df_sp_lab['cash_free_usd_est'] = pd.NA
    else:
        df_sp_lab['cash_available_usd'] = pd.NA
        df_sp_lab['cash_free_usd'] = pd.NA
        df_sp_lab['cash_available_usd_est'] = pd.NA
        df_sp_lab['cash_free_usd_est'] = pd.NA

    df_sp_lab['cash_available_cny'] = (cash_avail_cny if cash_avail_cny is not None else pd.NA)
    df_sp_lab['cash_free_cny'] = (cash_free_cny if cash_free_cny is not None else pd.NA)
    df_sp_lab['cash_available_total_cny'] = (cash_avail_total_cny if cash_avail_total_cny is not None else pd.NA)
    df_sp_lab['cash_free_total_cny'] = (cash_free_total_cny if cash_free_total_cny is not None else pd.NA)
    df_sp_lab['cash_secured_unavailable_reason'] = cash_secured_unavailable_reason or pd.NA
    if cash_secured_unavailable_reason:
        df_sp_lab['cash_secured_used_usd_total'] = pd.NA
        df_sp_lab['cash_secured_used_usd_symbol'] = pd.NA
        df_sp_lab['cash_secured_used_usd'] = pd.NA
        df_sp_lab['cash_secured_used_cny_total'] = pd.NA
        df_sp_lab['cash_secured_used_cny_symbol'] = pd.NA
        df_sp_lab['cash_secured_used_cny'] = pd.NA
        df_sp_lab['cash_free_usd'] = pd.NA
        df_sp_lab['cash_free_usd_est'] = pd.NA
        df_sp_lab['cash_free_cny'] = pd.NA
        df_sp_lab['cash_free_total_cny'] = pd.NA

    # Cash requirement
    try:
        if 'multiplier' in df_sp_lab.columns:
            m = df_sp_lab['multiplier'].map(_option_multiplier)
        else:
            m = pd.Series([pd.NA] * len(df_sp_lab), index=df_sp_lab.index, dtype='float64')

        strike = pd.to_numeric(df_sp_lab['strike'], errors='coerce')
        native_req = strike.astype(float) * m.astype(float)
        df_sp_lab['cash_requirement_unavailable_reason'] = pd.NA

        missing_strike = strike.isna() | (strike.astype(float) <= 0)
        missing_m = m.isna() | (m.astype(float) <= 0)
        if missing_strike.any():
            df_sp_lab.loc[missing_strike, 'cash_requirement_unavailable_reason'] = 'sell_put_candidate_strike_missing'
        if missing_m.any():
            df_sp_lab.loc[missing_m, 'cash_requirement_unavailable_reason'] = 'sell_put_candidate_multiplier_missing'

        ccy = ""
        if 'currency' in df_sp_lab.columns and len(df_sp_lab) > 0:
            ccy = normalize_scan_currency(df_sp_lab['currency'].iloc[0])
        if not ccy:
            df_sp_lab['cash_requirement_unavailable_reason'] = (
                df_sp_lab['cash_requirement_unavailable_reason']
                .fillna('')
                .astype(str)
                .where(lambda s: s.str.strip() != '', 'sell_put_candidate_currency_missing')
            )

        if ccy == 'USD':
            df_sp_lab['cash_required_usd'] = native_req
        else:
            df_sp_lab['cash_required_usd'] = pd.NA

        try:
            missing_req = missing_strike | missing_m
            if missing_req.any():
                df_sp_lab.loc[missing_req, 'cash_required_usd'] = pd.NA
        except Exception:
            pass

        k = exchange_rate_converter.native_to_cny(1.0, native_ccy=ccy) if ccy else None
        if k is None or k <= 0:
            df_sp_lab['cash_required_cny'] = pd.NA
        else:
            df_sp_lab['cash_required_cny'] = native_req.astype(float) * float(k)
            try:
                missing_req = missing_strike | missing_m
                if missing_req.any():
                    df_sp_lab.loc[missing_req, 'cash_required_cny'] = pd.NA
            except Exception:
                pass
    except Exception as e:
        log.warning("sell_put_cash: cash_required calc failed: %s", e)
        df_sp_lab['cash_required_usd'] = pd.NA
        df_sp_lab['cash_required_cny'] = pd.NA
        df_sp_lab['cash_requirement_unavailable_reason'] = 'sell_put_candidate_cash_requirement_calc_failed'

    # Canonical CSP capacity: gross assignment requirement in the option's
    # native currency; native cash first and fresh FX funds at 100%.
    df_sp_lab['cash_required_native'] = pd.NA
    df_sp_lab['cash_free_effective_native'] = pd.NA
    df_sp_lab['cash_available_effective_native'] = pd.NA
    df_sp_lab['cash_native_currency'] = pd.NA
    df_sp_lab['cash_capacity_basis'] = pd.NA
    df_sp_lab['max_new_contracts'] = 0
    df_sp_lab['cash_pool_additive_across_candidates'] = False
    capacity_authority = (
        portfolio_ctx.get("capacity_authority")
        if isinstance(portfolio_ctx, dict)
        and isinstance(portfolio_ctx.get("capacity_authority"), dict)
        else {}
    )
    df_sp_lab['capacity_identity_hash'] = (
        portfolio_ctx.get("capacity_identity_hash")
        if isinstance(portfolio_ctx, dict)
        else pd.NA
    )
    binding = broker_capacity_binding(portfolio_ctx)
    # Keep the legacy Futu column only for its own provider, never alias another broker.
    if binding.get("broker_id") == "longbridge":
        df_sp_lab['broker_id'] = binding["broker_id"]
        df_sp_lab['broker_account_id'] = binding["broker_account_id"]
        df_sp_lab = df_sp_lab.drop(columns=["futu_account_id"], errors="ignore")
    else:
        df_sp_lab['futu_account_id'] = capacity_authority.get("futu_account_id", pd.NA)
    df_sp_lab['capacity_trd_env'] = capacity_authority.get("trd_env", pd.NA)
    df_sp_lab['capacity_market'] = capacity_authority.get("market", pd.NA)
    df_sp_lab['capacity_source_observed_at'] = portfolio_ctx.get("cash_source_observed_at", pd.NA) if isinstance(portfolio_ctx, dict) else pd.NA
    df_sp_lab['capacity_authority_status'] = capacity_authority.get(
        "status", pd.NA
    )
    df_sp_lab['cash_fx_status'] = pd.NA
    cash_by_ccy, aggregate_cash = split_layered_cash_for_capacity(portfolio_ctx)
    fx_status = (
        portfolio_ctx.get("_sell_put_fx_status")
        if isinstance(portfolio_ctx, dict)
        else None
    )
    def convert(amount: float, source: str, target: str) -> float | None:
        return exchange_rate_converter.convert(amount, from_ccy=source, to_ccy=target)

    headroom_by_currency: dict[str, tuple[SellPutEffectiveCash, SellPutEffectiveCash]] = {}
    cny_headroom_by_currency: dict[str, tuple[float | None, float | None]] = {}
    columns = {
        key: df_sp_lab[key].tolist() for key in (
            "cash_native_currency", "cash_required_native", "cash_fx_status",
            "cash_secured_unavailable_reason",
            "cash_requirement_unavailable_reason", "cash_free_effective_native",
            "max_new_contracts", "cash_available_effective_native", "cash_capacity_basis",
            "cash_free_usd", "cash_free_total_cny", "cash_available_total_cny",
        )
    }
    currencies = df_sp_lab.get("currency", [None] * len(df_sp_lab))
    strikes = df_sp_lab.get("strike", [None] * len(df_sp_lab))
    multipliers = df_sp_lab.get("multiplier", [None] * len(df_sp_lab))
    haircut_pct = None
    for idx, (currency, strike, multiplier) in enumerate(zip(currencies, strikes, multipliers)):
        native = normalize_scan_currency(currency)
        if native:
            columns["cash_native_currency"][idx] = native
        req_dec = exact_put_contract_requirement(strike, multiplier)
        if req_dec is None:
            continue
        required = float(req_dec)
        columns["cash_required_native"][idx] = required
        if not native:
            continue

        if haircut_pct is None:
            haircut_pct = normalize_cross_currency_fx_haircut_pct(
                portfolio_ctx.get("cross_currency_fx_haircut_pct") if isinstance(portfolio_ctx, dict) else 0.0,
            )
        if cash_secured_unavailable_reason:
            columns["cash_fx_status"][idx] = cash_secured_unavailable_reason
            continue
        if native in blocked_currencies:
            sym_map = blocked_symbols_by_ccy.get(native) or {}
            scoped_reason = (
                ";".join(f"{sym}:{r}" for sym, r in sorted(sym_map.items()))
                or f"cash_secured_currency_unavailable:{native}"
            )
            columns["cash_secured_unavailable_reason"][idx] = scoped_reason
            columns["cash_fx_status"][idx] = scoped_reason
            continue

        if native not in headroom_by_currency:
            capacity_row = {"strike": strike, "multiplier": multiplier, "currency": native}
            capacity_kwargs = {
                "cash_by_currency": tuple((cash_by_ccy or {}).items()),
                "fx_status": fx_status,
                "cross_currency_fx_haircut_pct": haircut_pct,
                "blocked_currencies": blocked_currencies,
                "prepare_headroom": True,
                "aggregate_cash_by_currency": (
                    tuple(aggregate_cash.items()) if aggregate_cash is not None else None
                ),
            }
            gross_result = strategy_core.calculate_capacity(
                capacity_row, mode="put", exchange_rate_converter=exchange_rate_converter,
                capacity_inputs=strategy_core.PutCapacityInputs(**capacity_kwargs),
            )
            gross = gross_result["headroom"]
            gross_cash = gross_result["put_cash_free"]
            if collateral_error is not None:
                if not isinstance(collateral_error, (TypeError, ValueError)):
                    raise collateral_error
                net = SellPutEffectiveCash(False, native, None, "cash_capacity_inputs_invalid")
                free_cash, reason, max_contracts = None, net.reason, 0
            else:
                net_result = strategy_core.calculate_capacity(
                    capacity_row, mode="put", exchange_rate_converter=exchange_rate_converter,
                    capacity_inputs=strategy_core.PutCapacityInputs(
                        cash_secured_by_currency=tuple(total_by_ccy_norm.items()), **capacity_kwargs,
                    ),
                )
                net = net_result["headroom"]
                free_cash = net_result["put_cash_free"]
                reason = net_result["put_cash_capacity_reason"]
                max_contracts = net_result["max_new_contracts"]
            headroom_by_currency[native] = gross, net
        else:
            gross, net = headroom_by_currency[native]
            gross_cash, _ = strategy_core._headroom_for_requirement(gross, req_dec)
            free_cash, reason = strategy_core._headroom_for_requirement(net, req_dec)
            max_contracts = exact_whole_contracts_affordable(free_cash, req_dec) if free_cash is not None else 0

        columns["cash_fx_status"][idx] = reason or pd.NA
        if free_cash is None:
            raw_reason = columns["cash_requirement_unavailable_reason"][idx]
            if pd.isna(raw_reason) or not str(raw_reason).strip():
                columns["cash_requirement_unavailable_reason"][idx] = reason or "sell_put_cash_capacity_unavailable"
            continue
        columns["cash_free_effective_native"][idx] = free_cash
        columns["max_new_contracts"][idx] = max_contracts
        if gross_cash is not None:
            columns["cash_available_effective_native"][idx] = gross_cash
        basis_prefix = "same_currency_isolated" if partial_isolated else "same_currency_then_fx"
        columns["cash_capacity_basis"][idx] = f"{basis_prefix}:{native}"

        if native == "USD" and not usd_blocked:
            columns["cash_free_usd"][idx] = free_cash
        if not partial_isolated:
            if native not in cny_headroom_by_currency:
                cny_headroom_by_currency[native] = (
                    convert(free_cash, native, "CNY"),
                    convert(gross.cash_free, native, "CNY") if gross.cash_free is not None else None,
                )
            free_cny, available_cny = cny_headroom_by_currency[native]
            if free_cny is not None:
                columns["cash_free_total_cny"][idx] = free_cny
            if gross_cash is not None and available_cny is not None:
                columns["cash_available_total_cny"][idx] = available_cny

    for key, values in columns.items():
        df_sp_lab[key] = pd.Series(values, index=df_sp_lab.index, dtype=df_sp_lab[key].dtype)

    return df_sp_lab
