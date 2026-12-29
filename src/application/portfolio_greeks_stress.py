"""Read-only application service for account-level Portfolio Greeks (1σ) & 2D stress grid.

Supports two explicit, non-mixing data modes:
- ``source_mode = "live_read"`` (default): anchors a single request timestamp, reads all
  open options (both short and long) from SQLite ledger ``query_api``, stock holdings,
  quotes/IV/Greeks, RV, and FX rates under strict ``(account, broker, market)`` isolation.
- ``source_mode = "frozen_run"``: read-only replay of one sealed ``run_id`` directory;
  whenever long legs, stock holdings, or RV are missing from the sealed run, explicitly
  marks ``known_subset_only = True`` and lists every missing leg in ``unavailable_positions``.
"""

from __future__ import annotations

import csv
from datetime import date, datetime, timezone
from io import StringIO
import json
from pathlib import Path
from typing import Any, Callable, Mapping

from domain.domain.ledger.position_fields import normalize_account
from domain.domain.option_position_identity import normalize_broker
from domain.domain.portfolio_greeks_stress import (
    DEFAULT_SPOT_SHOCKS,
    DEFAULT_VOL_SHOCKS,
    compute_portfolio_greeks_and_stress,
)
from domain.domain.symbol_identity import canonical_symbol, symbol_market
from src.application.agent_tool_config import load_runtime_config
from src.application.ledger.query_api import (
    list_canonical_position_lot_snapshots,
    open_position_query_ledger_from_data_config,
)

from domain.domain.portfolio_query_enums import (
    PORTFOLIO_GREEKS_SOURCE_MODES as SOURCE_MODES,
)


class PortfolioGreeksStressInputError(ValueError):
    """Input validation error for portfolio Greeks & stress queries."""


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num == num else None


def _read_json_if_exists(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _read_csv_rows(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8-sig")
        return [dict(row) for row in csv.DictReader(StringIO(text))]
    except (OSError, UnicodeError, csv.Error):
        return []


def _contract_lookup_key(symbol: Any, option_type: Any, expiration: Any, strike: Any) -> tuple[str, str, str, str]:
    sym = canonical_symbol(symbol) or str(symbol or "").strip().upper()
    opt = str(option_type or "").strip().lower()
    exp = str(expiration or "").strip()[:10]
    strike_num = _safe_float(strike)
    strike_key = f"{strike_num:.6f}" if strike_num is not None else ""
    return (sym, opt, exp, strike_key)


def _extract_stock_positions_from_portfolio(
    portfolio: Mapping[str, Any] | None,
    *,
    market: str | None,
) -> list[dict[str, Any]]:
    if not isinstance(portfolio, Mapping):
        return []
    out: list[dict[str, Any]] = []
    raw_positions = portfolio.get("positions") or portfolio.get("stock_positions") or []
    if isinstance(raw_positions, Mapping):
        raw_positions = list(raw_positions.values())
    for item in raw_positions:
        if not isinstance(item, Mapping):
            continue
        sym = canonical_symbol(item.get("symbol") or item.get("code")) or str(item.get("symbol") or "").strip().upper()
        if not sym:
            continue
        sym_mkt = str(symbol_market(sym) or "").upper()
        if market and sym_mkt and sym_mkt != market:
            continue
        shares = _safe_float(item.get("shares") if item.get("shares") is not None else item.get("qty"))
        if shares is None or shares == 0.0:
            continue
        spot = _safe_float(
            item.get("spot")
            if item.get("spot") is not None
            else (item.get("last_price") if item.get("last_price") is not None else item.get("market_price"))
        )
        ccy = str(item.get("currency") or ("HKD" if sym_mkt == "HK" else "USD")).strip().upper()
        out.append({"symbol": sym, "currency": ccy, "shares": shares, "spot": spot})
    return out


def _extract_fx_from_portfolio(portfolio: Mapping[str, Any] | None) -> dict[str, float]:
    if not isinstance(portfolio, Mapping):
        return {}
    rates: dict[str, float] = {}
    for container_key in ("fx_rates", "exchange_rates", "rates"):
        raw = portfolio.get(container_key)
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                val = _safe_float(v)
                if val is not None and val > 0:
                    rates[str(k).strip().upper()] = val
    return rates


def _load_frozen_run_inputs(
    *,
    base_dir: Path,
    run_id: str,
    account: str,
    market: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, float], dict[str, float], list[dict[str, Any]], str | None]:
    run_dir = base_dir / "output_runs" / run_id
    acct_dir = run_dir / "accounts" / account
    state_dir = acct_dir / "state"
    unavailable_seed: list[dict[str, Any]] = []

    opt_ctx = _read_json_if_exists(state_dir / "option_positions_context.json")
    portfolio_ctx = _read_json_if_exists(state_dir / "portfolio_context.json")
    close_rows = _read_csv_rows(acct_dir / "close_advice.csv")

    # Index quotes & RV from sealed required_data CSVs and close_advice.csv
    quotes_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    rv_by_symbol: dict[str, float] = {}

    for row in close_rows:
        key = _contract_lookup_key(row.get("symbol"), row.get("option_type"), row.get("expiration"), row.get("strike"))
        if all(key):
            quotes_by_key[key] = row

    req_parsed = run_dir / "required_data" / "parsed"
    if req_parsed.is_dir():
        for csv_path in sorted(req_parsed.glob("*.csv")):
            for row in _read_csv_rows(csv_path):
                sym = canonical_symbol(row.get("symbol")) or str(row.get("symbol") or "").strip().upper()
                rv = _safe_float(row.get("term_matched_rv"))
                if sym and rv is not None and rv > 0 and sym not in rv_by_symbol:
                    rv_by_symbol[sym] = rv
                key = _contract_lookup_key(row.get("symbol") or sym, row.get("option_type"), row.get("expiration"), row.get("strike"))
                if all(key):
                    merged = dict(quotes_by_key.get(key, {}))
                    for field in ("spot", "bid", "ask", "implied_volatility", "iv", "delta", "gamma", "theta", "vega", "rho", "dte"):
                        if merged.get(field) in (None, "") and row.get(field) not in (None, ""):
                            merged[field] = row[field]
                    quotes_by_key[key] = merged

    option_positions: list[dict[str, Any]] = []
    if opt_ctx is None:
        unavailable_seed.append(
            {"asset_class": "option", "reason": "frozen_run_option_positions_context_missing"}
        )
    else:
        for pos in opt_ctx.get("open_positions_min") or []:
            if not isinstance(pos, Mapping):
                continue
            sym = canonical_symbol(pos.get("symbol")) or str(pos.get("symbol") or "").strip().upper()
            sym_mkt = str(symbol_market(sym) or "").upper()
            if market and sym_mkt and sym_mkt != market:
                continue
            exp = str(pos.get("expiration_ymd") or pos.get("expiration") or "").strip()[:10]
            key = _contract_lookup_key(sym, pos.get("option_type"), exp, pos.get("strike"))
            quote = quotes_by_key.get(key) or {}
            merged = {**dict(pos), **{k: v for k, v in quote.items() if v not in (None, "")}}
            merged["symbol"] = sym
            merged["expiration"] = exp
            merged.setdefault("side", str(pos.get("side") or "short").strip().lower())
            merged.setdefault("currency", str(pos.get("currency") or ("HKD" if sym_mkt == "HK" else "USD")).strip().upper())
            option_positions.append(merged)

    stock_positions = _extract_stock_positions_from_portfolio(portfolio_ctx, market=market)
    if portfolio_ctx is None:
        unavailable_seed.append(
            {"asset_class": "stock", "reason": "frozen_run_portfolio_context_missing"}
        )
    fx_rates = _extract_fx_from_portfolio(portfolio_ctx)
    as_of_utc = (
        str(opt_ctx.get("generated_at_utc") or "").strip() if isinstance(opt_ctx, Mapping) else None
    ) or None
    return option_positions, stock_positions, rv_by_symbol, fx_rates, unavailable_seed, as_of_utc


def query_portfolio_greeks_stress(
    *,
    account: str,
    config_key: str = "us",
    source_mode: str = "live_read",
    run_id: str | None = None,
    allow_closed_market_reference: bool = False,
    spot_shocks: tuple[float, ...] = DEFAULT_SPOT_SHOCKS,
    vol_shocks: tuple[float, ...] = DEFAULT_VOL_SHOCKS,
    base_dir: Path | None = None,
    option_positions_override: list[dict[str, Any]] | None = None,
    stock_positions_override: list[dict[str, Any]] | None = None,
    rv_by_symbol_override: Mapping[str, float] | None = None,
    fx_rates_override: Mapping[str, float] | None = None,
    now_utc: datetime | None = None,
    config_loader: Callable[..., tuple[Path, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run read-only account-level Greeks (1σ) & 2D stress grid analysis."""

    acct = normalize_account(account)
    if not acct:
        raise PortfolioGreeksStressInputError("account is required")
    mode = str(source_mode or "live_read").strip().lower()
    if mode not in SOURCE_MODES:
        raise PortfolioGreeksStressInputError(f"source_mode must be one of {SOURCE_MODES}")
    market_key = str(config_key or "us").strip().lower()
    market_norm = market_key.upper() if market_key in {"us", "hk"} else None
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)

    if option_positions_override is not None or stock_positions_override is not None:
        return compute_portfolio_greeks_and_stress(
            account=acct,
            market=market_norm,
            source_mode=mode,
            option_positions=option_positions_override or [],
            stock_positions=stock_positions_override or [],
            rv_by_symbol=rv_by_symbol_override or {},
            fx_rates=fx_rates_override,
            spot_shocks=spot_shocks,
            vol_shocks=vol_shocks,
            as_of_utc=now.isoformat().replace("+00:00", "Z"),
            quote_mode="closed_market_reference" if allow_closed_market_reference else "live",
        )

    loader = config_loader or load_runtime_config
    cfg_path, cfg = loader(config_key=market_key)
    resolved_base = Path(base_dir).resolve() if base_dir is not None else cfg_path.resolve().parent

    if mode == "frozen_run":
        run_id_norm = str(run_id or "").strip()
        if not run_id_norm or "/" in run_id_norm or "\\" in run_id_norm or run_id_norm in {".", ".."}:
            raise PortfolioGreeksStressInputError("run_id is required and must be path-safe for frozen_run mode")
        opts, stocks, rvs, fx, unavailable_seed, as_of_utc = _load_frozen_run_inputs(
            base_dir=resolved_base,
            run_id=run_id_norm,
            account=acct,
            market=market_norm,
        )
        return compute_portfolio_greeks_and_stress(
            account=acct,
            market=market_norm,
            source_mode="frozen_run",
            option_positions=opts,
            stock_positions=stocks,
            rv_by_symbol=rvs,
            fx_rates=fx or None,
            spot_shocks=spot_shocks,
            vol_shocks=vol_shocks,
            as_of_utc=as_of_utc or now.isoformat().replace("+00:00", "Z"),
            quote_mode="frozen_snapshot",
            unavailable_positions_seed=unavailable_seed,
        )

    # live_read mode: strictly isolated by (account, broker, market) using public ledger query_api
    accounts_cfg = cfg.get("accounts") if isinstance(cfg.get("accounts"), Mapping) else {}
    acct_cfg = accounts_cfg.get(acct) if isinstance(accounts_cfg.get(acct), Mapping) else {}
    portfolio_cfg = acct_cfg.get("portfolio") if isinstance(acct_cfg.get("portfolio"), Mapping) else cfg.get("portfolio")
    expected_broker = normalize_broker((portfolio_cfg or {}).get("broker") if isinstance(portfolio_cfg, Mapping) else None)

    option_positions: list[dict[str, Any]] = []
    unavailable_seed: list[dict[str, Any]] = []
    try:
        ledger = open_position_query_ledger_from_data_config(config=cfg, base_dir=resolved_base)
        snapshots = list_canonical_position_lot_snapshots(ledger, account=acct)
        today = now.date()
        for snap in snapshots:
            if not isinstance(snap, Mapping):
                continue
            fields = snap.get("fields") if isinstance(snap.get("fields"), Mapping) else snap
            contracts_open = _safe_float(fields.get("contracts_open"))
            if contracts_open is None or contracts_open <= 0:
                continue
            if expected_broker and normalize_broker(fields.get("broker")) != expected_broker:
                continue
            sym = canonical_symbol(fields.get("underlying_symbol") or fields.get("symbol")) or ""
            sym_mkt = str(symbol_market(sym) or "").upper()
            if market_norm and sym_mkt and sym_mkt != market_norm:
                continue
            exp_str = str(fields.get("expiration_ymd") or fields.get("expiration") or "").strip()[:10]
            try:
                dte_val = max(0, (date.fromisoformat(exp_str) - today).days)
            except ValueError:
                dte_val = None
            option_positions.append(
                {
                    "position_lot_id": snap.get("record_id") or fields.get("lot_id"),
                    "symbol": sym,
                    "option_type": str(fields.get("option_type") or "").strip().lower(),
                    "side": str(fields.get("side") or "short").strip().lower(),
                    "strike": _safe_float(fields.get("strike")),
                    "expiration": exp_str,
                    "dte": dte_val,
                    "contracts_open": contracts_open,
                    "multiplier": _safe_float(fields.get("multiplier")),
                    "currency": str(fields.get("currency") or ("HKD" if sym_mkt == "HK" else "USD")).strip().upper(),
                }
            )
    except Exception as exc:
        unavailable_seed.append(
            {"asset_class": "option", "reason": f"ledger_read_unavailable:{type(exc).__name__}"}
        )

    return compute_portfolio_greeks_and_stress(
        account=acct,
        market=market_norm,
        source_mode="live_read",
        option_positions=option_positions,
        stock_positions=[],
        rv_by_symbol={},
        fx_rates=None,
        spot_shocks=spot_shocks,
        vol_shocks=vol_shocks,
        as_of_utc=now.isoformat().replace("+00:00", "Z"),
        quote_mode="closed_market_reference" if allow_closed_market_reference else "live",
        unavailable_positions_seed=unavailable_seed,
    )


def render_portfolio_greeks_stress_text(payload: Mapping[str, Any]) -> str:
    lines = [
        f"账户组合 Greeks（1σ 归一化）与 2D 压力网格 | 账户: {payload.get('account')} | 市场: {payload.get('market') or 'ALL'}",
        f"数据模式: {payload.get('source_mode')} | 覆盖状态: {payload.get('coverage_status')} | 仅已知子集: {payload.get('known_subset_only')}",
        f"模型基线: {(payload.get('model_assumptions') or {}).get('pricing_model')}（欧式参考 + 美式内在价值下界）",
    ]
    if payload.get("american_model_caveat"):
        lines.append("⚠️ 美式偏差提示: " + "；".join(payload.get("american_model_caveat_reasons") or []))
    for ccy, totals in (payload.get("totals_by_currency") or {}).items():
        lines.append(
            f"[{ccy}] Net Delta Notional={totals.get('net_delta_notional'):,.2f} | "
            f"Gamma(1%)={totals.get('net_gamma_dollar_1pct'):,.2f} | "
            f"Theta/day={totals.get('net_theta_daily'):,.2f} | "
            f"Vega(1pt)={totals.get('net_vega_1pct'):,.2f} | "
            f"1σ Delta={totals.get('delta_1sigma_pnl'):,.2f} | 1σ Gamma={totals.get('gamma_1sigma_pnl'):,.2f}"
        )
    if payload.get("totals_cny") is not None:
        cny = payload["totals_cny"]
        lines.append(
            f"[CNY 折算] Net Delta Notional={cny.get('net_delta_notional'):,.2f} | "
            f"Theta/day={cny.get('net_theta_daily'):,.2f} | Vega(1pt)={cny.get('net_vega_1pct'):,.2f}"
        )
    else:
        lines.append(f"[CNY 折算] 不可用 ({payload.get('fx_status')})")
    for ccy, cells in (payload.get("stress_grid_by_currency") or {}).items():
        lines.append(f"--- 2D 压力网格 ({ccy}) ---")
        for cell in cells:
            lines.append(
                f"  dS={cell['spot_shock_pct']*100:+.0f}%  dSigma={cell['vol_shock_pt']*100:+.0f}pt  ->  PnL={cell['estimated_pnl']:+,.2f} {ccy}"
            )
    for warning in payload.get("warnings") or []:
        lines.append(f"⚠️ {warning}")
    if payload.get("unavailable_positions"):
        lines.append(f"缺失证据持仓数: {len(payload['unavailable_positions'])}（已排除于汇总，结果仅代表已知子集）")
    return "\n".join(lines) + "\n"


__all__ = [
    "PortfolioGreeksStressInputError",
    "SOURCE_MODES",
    "query_portfolio_greeks_stress",
    "render_portfolio_greeks_stress_text",
]
