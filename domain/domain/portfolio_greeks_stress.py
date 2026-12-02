"""Pure read-only account-level portfolio Greeks (1σ RV-normalized) and 2D stress grid.

Explicitly distinguishes:
- ``source_mode = "live_read"`` vs ``source_mode = "frozen_run"``
- ``coverage_status = "complete" | "partial" | "unavailable"``
- ``known_subset_only = True`` whenever any option leg (short or long) or stock holding lacks evidence
- European BSM reference baseline with American intrinsic floor and explicit ``american_model_caveat``.
"""

from __future__ import annotations

import math
from numbers import Real
from typing import Any, Iterable, Mapping

from domain.domain.bsm_lite import BSM_MODEL_NAME, bsm_greeks, bsm_price
from domain.domain.time_conventions import CALENDAR_DAYS_PER_YEAR, TRADING_DAYS_PER_YEAR

PORTFOLIO_GREEKS_STRESS_SCHEMA_VERSION = "portfolio.greeks_stress.v1"
DEFAULT_SPOT_SHOCKS: tuple[float, ...] = (-0.20, -0.10, -0.05, 0.0, 0.05, 0.10)
DEFAULT_VOL_SHOCKS: tuple[float, ...] = (0.0, 0.10)
DEFAULT_RISK_FREE_RATE_BY_CURRENCY: dict[str, float] = {
    "USD": 0.045,
    "HKD": 0.035,
    "CNY": 0.020,
}
_SQRT_252 = math.sqrt(TRADING_DAYS_PER_YEAR)


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Real):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str) and value.strip():
        try:
            num = float(value.strip())
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _intrinsic(option_type: str, *, spot: float, strike: float) -> float:
    return max(0.0, spot - strike) if option_type == "call" else max(0.0, strike - spot)


def _fx_to_cny(currency: str, fx_rates: Mapping[str, float] | None) -> float | None:
    ccy = str(currency or "").strip().upper()
    if ccy == "CNY":
        return 1.0
    if not isinstance(fx_rates, Mapping):
        return None
    rate = _finite_float(fx_rates.get(f"{ccy}CNY"))
    return rate if rate is not None and rate > 0 else None


def compute_portfolio_greeks_and_stress(
    *,
    account: str,
    market: str | None = None,
    source_mode: str = "live_read",
    option_positions: Iterable[Mapping[str, Any]] = (),
    stock_positions: Iterable[Mapping[str, Any]] = (),
    rv_by_symbol: Mapping[str, float] | None = None,
    fx_rates: Mapping[str, float] | None = None,
    spot_shocks: tuple[float, ...] = DEFAULT_SPOT_SHOCKS,
    vol_shocks: tuple[float, ...] = DEFAULT_VOL_SHOCKS,
    rate_by_currency: Mapping[str, float] | None = None,
    as_of_utc: str | None = None,
    quote_mode: str | None = None,
    unavailable_positions_seed: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Aggregate account Greeks (1σ RV-normalized) and compute 2D ``dS × dSigma`` stress grid.

    Stress P&L for every option leg is computed relative to its zero-shock European BSM value
    (with American intrinsic floor ``max(bsm, intrinsic)``), never mixing raw model value with
    market mid.
    """

    rates_map = {**DEFAULT_RISK_FREE_RATE_BY_CURRENCY, **dict(rate_by_currency or {})}
    rv_map = {
        str(k).strip().upper(): v
        for k, v in (rv_by_symbol or {}).items()
        if _finite_float(v) is not None and float(v) > 0
    }

    unavailable: list[dict[str, Any]] = [
        dict(item) for item in unavailable_positions_seed if isinstance(item, Mapping)
    ]
    by_currency: dict[str, dict[str, float]] = {}
    symbol_1sigma: dict[str, dict[str, Any]] = {}
    caveat_reasons: list[str] = []
    valued_option_count = 0
    valued_stock_count = 0
    total_option_count = 0
    total_stock_count = 0

    # Grid accumulator: currency -> (dS, dSigma) -> pnl
    grid_by_currency: dict[str, dict[tuple[float, float], float]] = {}

    def _ensure_currency(ccy: str) -> None:
        if ccy not in by_currency:
            by_currency[ccy] = {
                "net_delta_notional": 0.0,
                "net_gamma_dollar_1pct": 0.0,
                "net_theta_daily": 0.0,
                "net_vega_1pct": 0.0,
                "delta_1sigma_pnl": 0.0,
                "gamma_1sigma_pnl": 0.0,
            }
            grid_by_currency[ccy] = {
                (ds, dv): 0.0 for ds in spot_shocks for dv in vol_shocks
            }

    # 1. Process stock holdings (delta = +1 per share, gamma = theta = vega = 0)
    for stock in stock_positions:
        if not isinstance(stock, Mapping):
            continue
        total_stock_count += 1
        sym = str(stock.get("symbol") or "").strip().upper()
        ccy = str(stock.get("currency") or "").strip().upper()
        shares = _finite_float(stock.get("shares"))
        spot = _finite_float(stock.get("spot") if stock.get("spot") is not None else stock.get("last_price"))
        if not sym or not ccy or shares is None or shares == 0.0 or spot is None or spot <= 0.0:
            unavailable.append(
                {
                    "asset_class": "stock",
                    "symbol": sym or None,
                    "currency": ccy or None,
                    "reason": "stock_spot_or_quantity_unavailable",
                }
            )
            continue
        _ensure_currency(ccy)
        valued_stock_count += 1
        notional = shares * spot
        by_currency[ccy]["net_delta_notional"] += notional
        for ds in spot_shocks:
            pnl = shares * spot * ds
            for dv in vol_shocks:
                grid_by_currency[ccy][(ds, dv)] += pnl
        rv = _finite_float(rv_map.get(sym))
        if rv is not None and rv > 0:
            move_1s = spot * (rv / _SQRT_252)
            pnl_1s = shares * move_1s
            by_currency[ccy]["delta_1sigma_pnl"] += pnl_1s
            sym_entry = symbol_1sigma.setdefault(
                sym,
                {
                    "symbol": sym,
                    "currency": ccy,
                    "rv_annual": round(rv, 6),
                    "sigma_1d_pct": round(rv / _SQRT_252, 6),
                    "delta_1sigma_pnl": 0.0,
                    "gamma_1sigma_pnl": 0.0,
                    "net_gamma_dollar_1pct": 0.0,
                },
            )
            sym_entry["delta_1sigma_pnl"] += pnl_1s
        else:
            unavailable.append(
                {
                    "asset_class": "stock",
                    "symbol": sym,
                    "currency": ccy,
                    "reason": "realized_volatility_unavailable_for_1sigma",
                }
            )

    # 2. Process all open option legs (BOTH short and long!)
    for opt in option_positions:
        if not isinstance(opt, Mapping):
            continue
        total_option_count += 1
        sym = str(opt.get("symbol") or "").strip().upper()
        lot_id = str(opt.get("position_lot_id") or opt.get("lot_id") or "").strip() or None
        opt_type = str(opt.get("option_type") or "").strip().lower()
        side = str(opt.get("side") or "short").strip().lower()
        ccy = str(opt.get("currency") or "").strip().upper()
        qty = _finite_float(opt.get("contracts_open") if opt.get("contracts_open") is not None else opt.get("contracts"))
        mult = _finite_float(opt.get("multiplier"))
        spot = _finite_float(opt.get("spot"))
        strike = _finite_float(opt.get("strike"))
        dte = _finite_float(opt.get("dte"))
        iv = _finite_float(opt.get("implied_volatility") if opt.get("implied_volatility") is not None else opt.get("iv"))
        q_div = _finite_float(opt.get("dividend_yield")) or 0.0

        if (
            not sym
            or opt_type not in {"call", "put"}
            or side not in {"short", "long"}
            or not ccy
            or qty is None
            or qty <= 0.0
            or mult is None
            or mult <= 0.0
            or spot is None
            or spot <= 0.0
            or strike is None
            or strike <= 0.0
            or dte is None
            or dte < 0.0
            or iv is None
            or iv <= 0.0
        ):
            unavailable.append(
                {
                    "asset_class": "option",
                    "position_lot_id": lot_id,
                    "symbol": sym or None,
                    "option_type": opt_type or None,
                    "side": side or None,
                    "currency": ccy or None,
                    "reason": "option_quote_iv_or_contract_evidence_unavailable",
                }
            )
            continue

        _ensure_currency(ccy)
        valued_option_count += 1
        signed_units = (-qty if side == "short" else qty) * mult
        t_years = max(0.0, dte) / CALENDAR_DAYS_PER_YEAR
        rate = float(rates_map.get(ccy, 0.04))

        # Model caveats for American exercise distortion zones
        if opt_type == "put" and spot < strike * 0.90:
            caveat_reasons.append(f"{sym} 深度价内美式 Put（S={spot:g}<K={strike:g}）可能存在提前行权欧式偏差")
        if dte <= 2.0:
            caveat_reasons.append(f"{sym} 临到期合约（DTE={int(dte)}）Gamma/Pin 敏感度较高")
        if opt_type == "call" and spot > strike and q_div > 0.0:
            caveat_reasons.append(f"{sym} 价内含股息美式 Call 可能受除息提前指派影响")

        model_greeks = bsm_greeks(
            spot=spot,
            strike=strike,
            t_years=t_years,
            rate=rate,
            dividend_yield=q_div,
            sigma=iv,
            option_type=opt_type,
        )
        # Prefer provider Greeks when available; fall back to European BSM reference Greeks
        delta = _finite_float(opt.get("delta"))
        if delta is None:
            delta = model_greeks.delta
        gamma = _finite_float(opt.get("gamma"))
        if gamma is None:
            gamma = model_greeks.gamma
        theta_day = _finite_float(opt.get("theta"))
        if theta_day is None:
            theta_day = model_greeks.theta_per_day
        vega_1pct = _finite_float(opt.get("vega"))
        if vega_1pct is None:
            vega_1pct = model_greeks.vega_per_1pct

        delta_notional = signed_units * delta * spot
        gamma_dollar_1pct = signed_units * gamma * (spot * 0.01) * spot
        theta_daily = signed_units * theta_day
        vega_1pct_total = signed_units * vega_1pct

        by_currency[ccy]["net_delta_notional"] += delta_notional
        by_currency[ccy]["net_gamma_dollar_1pct"] += gamma_dollar_1pct
        by_currency[ccy]["net_theta_daily"] += theta_daily
        by_currency[ccy]["net_vega_1pct"] += vega_1pct_total

        # 1σ RV-normalized P&L
        rv = _finite_float(rv_map.get(sym))
        if rv is not None and rv > 0:
            move_1s = spot * (rv / _SQRT_252)
            d_pnl_1s = signed_units * delta * move_1s
            g_pnl_1s = 0.5 * signed_units * gamma * (move_1s ** 2)
            by_currency[ccy]["delta_1sigma_pnl"] += d_pnl_1s
            by_currency[ccy]["gamma_1sigma_pnl"] += g_pnl_1s
            sym_entry = symbol_1sigma.setdefault(
                sym,
                {
                    "symbol": sym,
                    "currency": ccy,
                    "rv_annual": round(rv, 6),
                    "sigma_1d_pct": round(rv / _SQRT_252, 6),
                    "delta_1sigma_pnl": 0.0,
                    "gamma_1sigma_pnl": 0.0,
                    "net_gamma_dollar_1pct": 0.0,
                },
            )
            sym_entry["delta_1sigma_pnl"] += d_pnl_1s
            sym_entry["gamma_1sigma_pnl"] += g_pnl_1s
            sym_entry["net_gamma_dollar_1pct"] += gamma_dollar_1pct
        else:
            unavailable.append(
                {
                    "asset_class": "option",
                    "position_lot_id": lot_id,
                    "symbol": sym,
                    "currency": ccy,
                    "reason": "realized_volatility_unavailable_for_1sigma",
                }
            )

        # 2D stress relative to zero-shock European BSM baseline (with American intrinsic floor)
        base_val = max(
            bsm_price(
                spot=spot,
                strike=strike,
                t_years=t_years,
                rate=rate,
                dividend_yield=q_div,
                sigma=iv,
                option_type=opt_type,
            ),
            _intrinsic(opt_type, spot=spot, strike=strike),
        )
        for ds in spot_shocks:
            shocked_spot = max(1e-6, spot * (1.0 + ds))
            for dv in vol_shocks:
                shocked_vol = max(0.01, iv + dv)
                shocked_val = max(
                    bsm_price(
                        spot=shocked_spot,
                        strike=strike,
                        t_years=t_years,
                        rate=rate,
                        dividend_yield=q_div,
                        sigma=shocked_vol,
                        option_type=opt_type,
                    ),
                    _intrinsic(opt_type, spot=shocked_spot, strike=strike),
                )
                grid_by_currency[ccy][(ds, dv)] += signed_units * (shocked_val - base_val)

    # Round per-currency metrics & stress cells
    rounded_by_currency: dict[str, dict[str, float]] = {}
    formatted_grid_by_currency: dict[str, list[dict[str, Any]]] = {}
    for ccy, metrics in sorted(by_currency.items()):
        rounded_by_currency[ccy] = {k: round(v, 4) for k, v in metrics.items()}
        cells: list[dict[str, Any]] = []
        for ds in spot_shocks:
            for dv in vol_shocks:
                cells.append(
                    {
                        "spot_shock_pct": ds,
                        "vol_shock_pt": dv,
                        "estimated_pnl": round(grid_by_currency[ccy][(ds, dv)], 2),
                    }
                )
        formatted_grid_by_currency[ccy] = cells

    # FX aggregation to CNY (fail-closed: never fabricate CNY totals when any FX rate is missing)
    fx_available_all = True
    fx_used: dict[str, float] = {}
    for ccy in sorted(by_currency):
        rate_cny = _fx_to_cny(ccy, fx_rates)
        if rate_cny is None:
            fx_available_all = False
        else:
            fx_used[f"{ccy}CNY"] = rate_cny

    totals_cny: dict[str, float] | None = None
    stress_grid_cny: list[dict[str, Any]] | None = None
    if by_currency and fx_available_all:
        totals_cny = {
            key: round(
                sum(by_currency[ccy][key] * fx_used[f"{ccy}CNY"] for ccy in by_currency),
                4,
            )
            for key in (
                "net_delta_notional",
                "net_gamma_dollar_1pct",
                "net_theta_daily",
                "net_vega_1pct",
                "delta_1sigma_pnl",
                "gamma_1sigma_pnl",
            )
        }
        stress_grid_cny = [
            {
                "spot_shock_pct": ds,
                "vol_shock_pt": dv,
                "estimated_pnl_cny": round(
                    sum(grid_by_currency[ccy][(ds, dv)] * fx_used[f"{ccy}CNY"] for ccy in by_currency),
                    2,
                ),
            }
            for ds in spot_shocks
            for dv in vol_shocks
        ]

    # Negative Gamma drift warnings
    warnings: list[str] = []
    for sym, entry in sorted(symbol_1sigma.items()):
        entry["delta_1sigma_pnl"] = round(entry["delta_1sigma_pnl"], 2)
        entry["gamma_1sigma_pnl"] = round(entry["gamma_1sigma_pnl"], 2)
        entry["net_gamma_dollar_1pct"] = round(entry["net_gamma_dollar_1pct"], 2)
        if entry["gamma_1sigma_pnl"] < 0:
            warnings.append(
                f"{sym} 呈负 Gamma（1σ 二阶加速度约 {entry['gamma_1sigma_pnl']:+.2f} {entry['currency']}），"
                "单边大幅波动时 Delta 敞口会加速恶化。"
            )

    total_positions = total_option_count + total_stock_count
    valued_total = valued_option_count + valued_stock_count
    known_subset_only = bool(unavailable)
    if total_positions == 0 and not unavailable:
        coverage_status = "complete"
    elif valued_total == 0 and unavailable:
        coverage_status = "unavailable"
    elif unavailable:
        coverage_status = "partial"
    else:
        coverage_status = "complete"

    return {
        "schema_version": PORTFOLIO_GREEKS_STRESS_SCHEMA_VERSION,
        "account": str(account or "").strip().lower(),
        "market": str(market or "").strip().upper() or None,
        "source_mode": str(source_mode),
        "quote_mode": quote_mode,
        "as_of_utc": as_of_utc,
        "coverage_status": coverage_status,
        "known_subset_only": known_subset_only,
        "position_counts": {
            "options_total": total_option_count,
            "options_valued": valued_option_count,
            "stocks_total": total_stock_count,
            "stocks_valued": valued_stock_count,
        },
        "model_assumptions": {
            "pricing_model": BSM_MODEL_NAME,
            "risk_free_rate_by_currency": {
                ccy: float(rates_map.get(ccy, 0.04)) for ccy in sorted(by_currency)
            },
            "stress_baseline": "zero_shock_european_bsm_with_american_intrinsic_floor",
            "spot_shocks": list(spot_shocks),
            "vol_shocks": list(vol_shocks),
        },
        "american_model_caveat": bool(caveat_reasons),
        "american_model_caveat_reasons": list(dict.fromkeys(caveat_reasons)),
        "fx_status": "available" if (not by_currency or fx_available_all) else "fx_unavailable",
        "fx_rates_used": fx_used,
        "totals_by_currency": rounded_by_currency,
        "totals_cny": totals_cny,
        "by_symbol_1sigma": sorted(symbol_1sigma.values(), key=lambda item: item["symbol"]),
        "stress_grid_by_currency": formatted_grid_by_currency,
        "stress_grid_cny": stress_grid_cny,
        "warnings": warnings,
        "unavailable_positions": unavailable,
    }


__all__ = [
    "DEFAULT_RISK_FREE_RATE_BY_CURRENCY",
    "DEFAULT_SPOT_SHOCKS",
    "DEFAULT_VOL_SHOCKS",
    "PORTFOLIO_GREEKS_STRESS_SCHEMA_VERSION",
    "compute_portfolio_greeks_and_stress",
]
