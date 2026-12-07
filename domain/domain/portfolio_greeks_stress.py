"""Pure read-only account-level portfolio Greeks (1σ RV-normalized) and 2D stress grid.

Explicitly distinguishes:
- ``source_mode = "live_read"`` vs ``source_mode = "frozen_run"``
- ``coverage_status = "complete" | "partial" | "unavailable"``
- ``known_subset_only = True`` whenever any option leg (short or long) or stock holding lacks evidence
- European BSM reference baseline with American intrinsic floor and explicit ``american_model_caveat``.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from numbers import Real
from typing import Any, Iterable, Mapping

from domain.domain.bsm_lite import BSM_MODEL_NAME, _price_grid, bsm_greeks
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
_CURRENCY_METRIC_KEYS: tuple[str, ...] = (
    "net_delta_notional",
    "net_gamma_dollar_1pct",
    "net_theta_daily",
    "net_vega_1pct",
    "delta_1sigma_pnl",
    "gamma_1sigma_pnl",
)


@dataclass(frozen=True)
class _StockLeg:
    symbol: str
    currency: str
    shares: float
    spot: float


@dataclass(frozen=True)
class _OptionLeg:
    position_lot_id: str | None
    symbol: str
    option_type: str
    side: str
    currency: str
    contracts_open: float
    multiplier: float
    spot: float
    strike: float
    dte: float
    implied_volatility: float
    dividend_yield: float
    provider_delta: float | None
    provider_gamma: float | None
    provider_theta: float | None
    provider_vega: float | None


@dataclass(frozen=True)
class _StockLegContribution:
    symbol: str
    currency: str
    delta_notional: float
    rv: float | None
    delta_1sigma_pnl: float
    rv_unavailable_record: dict[str, Any] | None
    stress_grid_deltas: dict[tuple[float, float], float]


@dataclass(frozen=True)
class _OptionLegContribution:
    symbol: str
    currency: str
    delta_notional: float
    gamma_dollar_1pct: float
    theta_daily: float
    vega_1pct_total: float
    caveat_reasons: tuple[str, ...]
    rv: float | None
    delta_1sigma_pnl: float
    gamma_1sigma_pnl: float
    rv_unavailable_record: dict[str, Any] | None
    stress_grid_deltas: dict[tuple[float, float], float]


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


def _normalize_rv_map(rv_by_symbol: Mapping[str, float] | None) -> dict[str, float]:
    normalized: dict[str, float] = {}
    for key, value in (rv_by_symbol or {}).items():
        parsed = _finite_float(value)
        if parsed is not None and parsed > 0:
            normalized[str(key).strip().upper()] = parsed
    return normalized


def _ensure_currency_buckets(
    by_currency: dict[str, dict[str, float]],
    grid_by_currency: dict[str, dict[tuple[float, float], float]],
    ccy: str,
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
) -> None:
    if ccy not in by_currency:
        by_currency[ccy] = {key: 0.0 for key in _CURRENCY_METRIC_KEYS}
        grid_by_currency[ccy] = {(ds, dv): 0.0 for ds in spot_shocks for dv in vol_shocks}


def _ensure_symbol_1sigma_entry(
    symbol_1sigma: dict[str, dict[str, Any]],
    *,
    symbol: str,
    currency: str,
    rv: float,
) -> dict[str, Any]:
    return symbol_1sigma.setdefault(
        symbol,
        {
            "symbol": symbol,
            "currency": currency,
            "rv_annual": round(rv, 6),
            "sigma_1d_pct": round(rv / _SQRT_252, 6),
            "delta_1sigma_pnl": 0.0,
            "gamma_1sigma_pnl": 0.0,
            "net_gamma_dollar_1pct": 0.0,
        },
    )


def _clean_text(value: Any, *, default: str = "") -> str:
    return str(value or default).strip()


def _first_present(mapping: Mapping[str, Any], primary: str, fallback: str) -> Any:
    value = mapping.get(primary)
    return value if value is not None else mapping.get(fallback)


def _is_positive(value: float | None) -> bool:
    return value is not None and value > 0.0


def _parse_stock_leg(stock: Mapping[str, Any]) -> tuple[_StockLeg | None, dict[str, Any] | None]:
    sym = _clean_text(stock.get("symbol")).upper()
    ccy = _clean_text(stock.get("currency")).upper()
    shares = _finite_float(stock.get("shares"))
    spot = _finite_float(_first_present(stock, "spot", "last_price"))
    if not sym or not ccy or shares is None or shares == 0.0 or not _is_positive(spot):
        return None, {
            "asset_class": "stock",
            "symbol": sym or None,
            "currency": ccy or None,
            "reason": "stock_spot_or_quantity_unavailable",
        }
    return _StockLeg(symbol=sym, currency=ccy, shares=shares, spot=float(spot)), None


def _option_evidence_valid(
    *,
    sym: str,
    ccy: str,
    opt_type: str,
    side: str,
    dte: float | None,
    positives: tuple[float | None, ...],
) -> bool:
    if not sym or not ccy or opt_type not in {"call", "put"} or side not in {"short", "long"}:
        return False
    if dte is None or dte < 0.0:
        return False
    return all(_is_positive(value) for value in positives)


def _parse_option_leg(opt: Mapping[str, Any]) -> tuple[_OptionLeg | None, dict[str, Any] | None]:
    sym = _clean_text(opt.get("symbol")).upper()
    lot_id = _clean_text(opt.get("position_lot_id") or opt.get("lot_id")) or None
    opt_type = _clean_text(opt.get("option_type")).lower()
    side = _clean_text(opt.get("side"), default="short").lower()
    ccy = _clean_text(opt.get("currency")).upper()

    qty = _finite_float(_first_present(opt, "contracts_open", "contracts"))
    mult = _finite_float(opt.get("multiplier"))
    spot = _finite_float(opt.get("spot"))
    strike = _finite_float(opt.get("strike"))
    dte = _finite_float(opt.get("dte"))
    iv = _finite_float(_first_present(opt, "implied_volatility", "iv"))
    q_div = _finite_float(opt.get("dividend_yield"))
    q_div_val = 0.0 if q_div is None else q_div

    if not _option_evidence_valid(
        sym=sym,
        ccy=ccy,
        opt_type=opt_type,
        side=side,
        dte=dte,
        positives=(qty, mult, spot, strike, iv),
    ):
        return None, {
            "asset_class": "option",
            "position_lot_id": lot_id,
            "symbol": sym or None,
            "option_type": opt_type or None,
            "side": side or None,
            "currency": ccy or None,
            "reason": "option_quote_iv_or_contract_evidence_unavailable",
        }

    return (
        _OptionLeg(
            position_lot_id=lot_id,
            symbol=sym,
            option_type=opt_type,
            side=side,
            currency=ccy,
            contracts_open=float(qty),
            multiplier=float(mult),
            spot=float(spot),
            strike=float(strike),
            dte=float(dte),
            implied_volatility=float(iv),
            dividend_yield=q_div_val,
            provider_delta=_finite_float(opt.get("delta")),
            provider_gamma=_finite_float(opt.get("gamma")),
            provider_theta=_finite_float(opt.get("theta")),
            provider_vega=_finite_float(opt.get("vega")),
        ),
        None,
    )


def _compute_stock_leg_contribution(
    leg: _StockLeg,
    *,
    rv: float | None,
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
) -> _StockLegContribution:
    stress_deltas = {
        (ds, dv): leg.shares * leg.spot * ds
        for ds in spot_shocks
        for dv in vol_shocks
    }
    if rv is not None and rv > 0:
        move_1s = leg.spot * (rv / _SQRT_252)
        return _StockLegContribution(
            symbol=leg.symbol,
            currency=leg.currency,
            delta_notional=leg.shares * leg.spot,
            rv=rv,
            delta_1sigma_pnl=leg.shares * move_1s,
            rv_unavailable_record=None,
            stress_grid_deltas=stress_deltas,
        )
    return _StockLegContribution(
        symbol=leg.symbol,
        currency=leg.currency,
        delta_notional=leg.shares * leg.spot,
        rv=None,
        delta_1sigma_pnl=0.0,
        rv_unavailable_record={
            "asset_class": "stock",
            "symbol": leg.symbol,
            "currency": leg.currency,
            "reason": "realized_volatility_unavailable_for_1sigma",
        },
        stress_grid_deltas=stress_deltas,
    )


def _option_model_caveats(leg: _OptionLeg) -> tuple[str, ...]:
    reasons: list[str] = []
    if leg.option_type == "put" and leg.spot < leg.strike * 0.90:
        reasons.append(f"{leg.symbol} 深度价内美式 Put（S={leg.spot:g}<K={leg.strike:g}）可能存在提前行权欧式偏差")
    if leg.dte <= 2.0:
        reasons.append(f"{leg.symbol} 临到期合约（DTE={int(leg.dte)}）Gamma/Pin 敏感度较高")
    if leg.option_type == "call" and leg.spot > leg.strike and leg.dividend_yield > 0.0:
        reasons.append(f"{leg.symbol} 价内含股息美式 Call 可能受除息提前指派影响")
    return tuple(reasons)


def _resolve_option_greeks(
    leg: _OptionLeg,
    *,
    t_years: float,
    rate: float,
) -> tuple[float, float, float, float]:
    if (
        leg.provider_delta is not None and leg.provider_gamma is not None
        and leg.provider_theta is not None and leg.provider_vega is not None
    ):
        return leg.provider_delta, leg.provider_gamma, leg.provider_theta, leg.provider_vega
    model_greeks = bsm_greeks(
        spot=leg.spot,
        strike=leg.strike,
        t_years=t_years,
        rate=rate,
        dividend_yield=leg.dividend_yield,
        sigma=leg.implied_volatility,
        option_type=leg.option_type,
    )
    delta = leg.provider_delta if leg.provider_delta is not None else model_greeks.delta
    gamma = leg.provider_gamma if leg.provider_gamma is not None else model_greeks.gamma
    theta_day = leg.provider_theta if leg.provider_theta is not None else model_greeks.theta_per_day
    vega_1pct = leg.provider_vega if leg.provider_vega is not None else model_greeks.vega_per_1pct
    return delta, gamma, theta_day, vega_1pct


def _option_stress_grid_deltas(
    leg: _OptionLeg,
    *,
    signed_units: float,
    t_years: float,
    rate: float,
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
) -> dict[tuple[float, float], float]:
    shocked_spots = tuple(max(1e-6, leg.spot * (1.0 + ds)) for ds in spot_shocks)
    shocked_vols = tuple(max(0.01, leg.implied_volatility + dv) for dv in vol_shocks)
    base_price, grid = _price_grid(
        spot=leg.spot, strike=leg.strike, t_years=t_years, rate=rate,
        dividend_yield=leg.dividend_yield, sigma=leg.implied_volatility,
        option_type=leg.option_type, shocked_spots=shocked_spots, shocked_vols=shocked_vols,
    )
    base_val = max(base_price, _intrinsic(leg.option_type, spot=leg.spot, strike=leg.strike))
    deltas: dict[tuple[float, float], float] = {}
    for ds, shocked_spot, prices in zip(spot_shocks, shocked_spots, grid):
        intrinsic = _intrinsic(leg.option_type, spot=shocked_spot, strike=leg.strike)
        for dv, price in zip(vol_shocks, prices):
            deltas[(ds, dv)] = signed_units * (max(price, intrinsic) - base_val)
    return deltas


def _compute_option_leg_contribution(
    leg: _OptionLeg,
    *,
    rate: float,
    rv: float | None,
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
) -> _OptionLegContribution:
    signed_units = (-leg.contracts_open if leg.side == "short" else leg.contracts_open) * leg.multiplier
    t_years = max(0.0, leg.dte) / CALENDAR_DAYS_PER_YEAR
    caveats = _option_model_caveats(leg)
    delta, gamma, theta_day, vega_1pct = _resolve_option_greeks(leg, t_years=t_years, rate=rate)

    delta_notional = signed_units * delta * leg.spot
    gamma_dollar_1pct = signed_units * gamma * (leg.spot * 0.01) * leg.spot
    theta_daily = signed_units * theta_day
    vega_1pct_total = signed_units * vega_1pct

    if rv is not None and rv > 0:
        move_1s = leg.spot * (rv / _SQRT_252)
        d_pnl_1s = signed_units * delta * move_1s
        g_pnl_1s = 0.5 * signed_units * gamma * (move_1s ** 2)
        rv_val: float | None = rv
        rv_unavailable: dict[str, Any] | None = None
    else:
        d_pnl_1s = 0.0
        g_pnl_1s = 0.0
        rv_val = None
        rv_unavailable = {
            "asset_class": "option",
            "position_lot_id": leg.position_lot_id,
            "symbol": leg.symbol,
            "currency": leg.currency,
            "reason": "realized_volatility_unavailable_for_1sigma",
        }

    stress_deltas = _option_stress_grid_deltas(
        leg,
        signed_units=signed_units,
        t_years=t_years,
        rate=rate,
        spot_shocks=spot_shocks,
        vol_shocks=vol_shocks,
    )
    return _OptionLegContribution(
        symbol=leg.symbol,
        currency=leg.currency,
        delta_notional=delta_notional,
        gamma_dollar_1pct=gamma_dollar_1pct,
        theta_daily=theta_daily,
        vega_1pct_total=vega_1pct_total,
        caveat_reasons=caveats,
        rv=rv_val,
        delta_1sigma_pnl=d_pnl_1s,
        gamma_1sigma_pnl=g_pnl_1s,
        rv_unavailable_record=rv_unavailable,
        stress_grid_deltas=stress_deltas,
    )


def _apply_stock_contribution(
    contribution: _StockLegContribution,
    *,
    by_currency: dict[str, dict[str, float]],
    grid_by_currency: dict[str, dict[tuple[float, float], float]],
    symbol_1sigma: dict[str, dict[str, Any]],
    unavailable: list[dict[str, Any]],
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
) -> None:
    ccy = contribution.currency
    _ensure_currency_buckets(by_currency, grid_by_currency, ccy, spot_shocks, vol_shocks)
    by_currency[ccy]["net_delta_notional"] += contribution.delta_notional
    for cell_key, delta_pnl in contribution.stress_grid_deltas.items():
        grid_by_currency[ccy][cell_key] += delta_pnl
    if contribution.rv is not None:
        by_currency[ccy]["delta_1sigma_pnl"] += contribution.delta_1sigma_pnl
        sym_entry = _ensure_symbol_1sigma_entry(
            symbol_1sigma, symbol=contribution.symbol, currency=ccy, rv=contribution.rv
        )
        sym_entry["delta_1sigma_pnl"] += contribution.delta_1sigma_pnl
    elif contribution.rv_unavailable_record is not None:
        unavailable.append(contribution.rv_unavailable_record)


def _apply_option_contribution(
    contribution: _OptionLegContribution,
    *,
    by_currency: dict[str, dict[str, float]],
    grid_by_currency: dict[str, dict[tuple[float, float], float]],
    symbol_1sigma: dict[str, dict[str, Any]],
    caveat_reasons: list[str],
    unavailable: list[dict[str, Any]],
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
) -> None:
    ccy = contribution.currency
    _ensure_currency_buckets(by_currency, grid_by_currency, ccy, spot_shocks, vol_shocks)
    caveat_reasons.extend(contribution.caveat_reasons)
    by_currency[ccy]["net_delta_notional"] += contribution.delta_notional
    by_currency[ccy]["net_gamma_dollar_1pct"] += contribution.gamma_dollar_1pct
    by_currency[ccy]["net_theta_daily"] += contribution.theta_daily
    by_currency[ccy]["net_vega_1pct"] += contribution.vega_1pct_total
    if contribution.rv is not None:
        by_currency[ccy]["delta_1sigma_pnl"] += contribution.delta_1sigma_pnl
        by_currency[ccy]["gamma_1sigma_pnl"] += contribution.gamma_1sigma_pnl
        sym_entry = _ensure_symbol_1sigma_entry(
            symbol_1sigma, symbol=contribution.symbol, currency=ccy, rv=contribution.rv
        )
        sym_entry["delta_1sigma_pnl"] += contribution.delta_1sigma_pnl
        sym_entry["gamma_1sigma_pnl"] += contribution.gamma_1sigma_pnl
        sym_entry["net_gamma_dollar_1pct"] += contribution.gamma_dollar_1pct
    elif contribution.rv_unavailable_record is not None:
        unavailable.append(contribution.rv_unavailable_record)
    for cell_key, delta_pnl in contribution.stress_grid_deltas.items():
        grid_by_currency[ccy][cell_key] += delta_pnl


def _format_currency_outputs(
    by_currency: Mapping[str, Mapping[str, float]],
    grid_by_currency: Mapping[str, Mapping[tuple[float, float], float]],
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
) -> tuple[dict[str, dict[str, float]], dict[str, list[dict[str, Any]]]]:
    rounded_by_currency: dict[str, dict[str, float]] = {}
    formatted_grid_by_currency: dict[str, list[dict[str, Any]]] = {}
    for ccy, metrics in sorted(by_currency.items()):
        rounded_by_currency[ccy] = {key: round(val, 4) for key, val in metrics.items()}
        formatted_grid_by_currency[ccy] = [
            {
                "spot_shock_pct": ds,
                "vol_shock_pt": dv,
                "estimated_pnl": round(grid_by_currency[ccy][(ds, dv)], 2),
            }
            for ds in spot_shocks
            for dv in vol_shocks
        ]
    return rounded_by_currency, formatted_grid_by_currency


def _aggregate_fx_to_cny(
    by_currency: Mapping[str, Mapping[str, float]],
    grid_by_currency: Mapping[str, Mapping[tuple[float, float], float]],
    fx_rates: Mapping[str, float] | None,
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
) -> tuple[bool, dict[str, float], dict[str, float] | None, list[dict[str, Any]] | None]:
    fx_available_all = True
    fx_used: dict[str, float] = {}
    for ccy in sorted(by_currency):
        rate_cny = _fx_to_cny(ccy, fx_rates)
        if rate_cny is None:
            fx_available_all = False
        else:
            fx_used[f"{ccy}CNY"] = rate_cny

    if not by_currency or not fx_available_all:
        return fx_available_all, fx_used, None, None

    totals_cny = {
        key: round(
            sum(by_currency[ccy][key] * fx_used[f"{ccy}CNY"] for ccy in by_currency),
            4,
        )
        for key in _CURRENCY_METRIC_KEYS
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
    return fx_available_all, fx_used, totals_cny, stress_grid_cny


def _finalize_symbol_1sigma(
    symbol_1sigma: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    for _sym, entry in sorted(symbol_1sigma.items()):
        entry["delta_1sigma_pnl"] = round(entry["delta_1sigma_pnl"], 2)
        entry["gamma_1sigma_pnl"] = round(entry["gamma_1sigma_pnl"], 2)
        entry["net_gamma_dollar_1pct"] = round(entry["net_gamma_dollar_1pct"], 2)
        if entry["gamma_1sigma_pnl"] < 0:
            warnings.append(
                f"{entry['symbol']} 呈负 Gamma（1σ 二阶加速度约 {entry['gamma_1sigma_pnl']:+.2f} {entry['currency']}），"
                "单边大幅波动时 Delta 敞口会加速恶化。"
            )
        entries.append(entry)
    return entries, warnings


def _determine_coverage_status(*, total_positions: int, valued_total: int, has_unavailable: bool) -> str:
    if total_positions == 0 and not has_unavailable:
        return "complete"
    if valued_total == 0 and has_unavailable:
        return "unavailable"
    if has_unavailable:
        return "partial"
    return "complete"


def _accumulate_stock_positions(
    stock_positions: Iterable[Mapping[str, Any]],
    *,
    rv_map: Mapping[str, float],
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
    by_currency: dict[str, dict[str, float]],
    grid_by_currency: dict[str, dict[tuple[float, float], float]],
    symbol_1sigma: dict[str, dict[str, Any]],
    unavailable: list[dict[str, Any]],
) -> tuple[int, int]:
    total_count = 0
    valued_count = 0
    for stock in stock_positions:
        if not isinstance(stock, Mapping):
            continue
        total_count += 1
        stock_leg, unavailable_record = _parse_stock_leg(stock)
        if stock_leg is None:
            if unavailable_record is not None:
                unavailable.append(unavailable_record)
            continue
        valued_count += 1
        stock_contrib = _compute_stock_leg_contribution(
            stock_leg,
            rv=rv_map.get(stock_leg.symbol),
            spot_shocks=spot_shocks,
            vol_shocks=vol_shocks,
        )
        _apply_stock_contribution(
            stock_contrib,
            by_currency=by_currency,
            grid_by_currency=grid_by_currency,
            symbol_1sigma=symbol_1sigma,
            unavailable=unavailable,
            spot_shocks=spot_shocks,
            vol_shocks=vol_shocks,
        )
    return total_count, valued_count


def _accumulate_option_positions(
    option_positions: Iterable[Mapping[str, Any]],
    *,
    rates_map: Mapping[str, float],
    rv_map: Mapping[str, float],
    spot_shocks: tuple[float, ...],
    vol_shocks: tuple[float, ...],
    by_currency: dict[str, dict[str, float]],
    grid_by_currency: dict[str, dict[tuple[float, float], float]],
    symbol_1sigma: dict[str, dict[str, Any]],
    caveat_reasons: list[str],
    unavailable: list[dict[str, Any]],
) -> tuple[int, int]:
    total_count = 0
    valued_count = 0
    for opt in option_positions:
        if not isinstance(opt, Mapping):
            continue
        total_count += 1
        opt_leg, unavailable_record = _parse_option_leg(opt)
        if opt_leg is None:
            if unavailable_record is not None:
                unavailable.append(unavailable_record)
            continue
        valued_count += 1
        opt_contrib = _compute_option_leg_contribution(
            opt_leg,
            rate=float(rates_map.get(opt_leg.currency, 0.04)),
            rv=rv_map.get(opt_leg.symbol),
            spot_shocks=spot_shocks,
            vol_shocks=vol_shocks,
        )
        _apply_option_contribution(
            opt_contrib,
            by_currency=by_currency,
            grid_by_currency=grid_by_currency,
            symbol_1sigma=symbol_1sigma,
            caveat_reasons=caveat_reasons,
            unavailable=unavailable,
            spot_shocks=spot_shocks,
            vol_shocks=vol_shocks,
        )
    return total_count, valued_count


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
    rv_map = _normalize_rv_map(rv_by_symbol)
    unavailable: list[dict[str, Any]] = [
        dict(item) for item in unavailable_positions_seed if isinstance(item, Mapping)
    ]
    by_currency: dict[str, dict[str, float]] = {}
    grid_by_currency: dict[str, dict[tuple[float, float], float]] = {}
    symbol_1sigma: dict[str, dict[str, Any]] = {}
    caveat_reasons: list[str] = []

    total_stock_count, valued_stock_count = _accumulate_stock_positions(
        stock_positions,
        rv_map=rv_map,
        spot_shocks=spot_shocks,
        vol_shocks=vol_shocks,
        by_currency=by_currency,
        grid_by_currency=grid_by_currency,
        symbol_1sigma=symbol_1sigma,
        unavailable=unavailable,
    )
    total_option_count, valued_option_count = _accumulate_option_positions(
        option_positions,
        rates_map=rates_map,
        rv_map=rv_map,
        spot_shocks=spot_shocks,
        vol_shocks=vol_shocks,
        by_currency=by_currency,
        grid_by_currency=grid_by_currency,
        symbol_1sigma=symbol_1sigma,
        caveat_reasons=caveat_reasons,
        unavailable=unavailable,
    )

    rounded_by_currency, formatted_grid_by_currency = _format_currency_outputs(
        by_currency, grid_by_currency, spot_shocks, vol_shocks
    )
    fx_available_all, fx_used, totals_cny, stress_grid_cny = _aggregate_fx_to_cny(
        by_currency, grid_by_currency, fx_rates, spot_shocks, vol_shocks
    )
    by_symbol_1sigma, warnings = _finalize_symbol_1sigma(symbol_1sigma)
    coverage_status = _determine_coverage_status(
        total_positions=total_option_count + total_stock_count,
        valued_total=valued_option_count + valued_stock_count,
        has_unavailable=bool(unavailable),
    )

    return {
        "schema_version": PORTFOLIO_GREEKS_STRESS_SCHEMA_VERSION,
        "account": _clean_text(account).lower(),
        "market": _clean_text(market).upper() or None,
        "source_mode": str(source_mode),
        "quote_mode": quote_mode,
        "as_of_utc": as_of_utc,
        "coverage_status": coverage_status,
        "known_subset_only": bool(unavailable),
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
        "by_symbol_1sigma": by_symbol_1sigma,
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
