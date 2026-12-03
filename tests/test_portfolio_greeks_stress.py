from __future__ import annotations

import json
from pathlib import Path

import pytest

from domain.domain.portfolio_greeks_stress import compute_portfolio_greeks_and_stress
from src.application.portfolio_greeks_stress import (
    query_portfolio_greeks_stress,
    render_portfolio_greeks_stress_text,
)


def test_portfolio_greeks_stress_covers_short_long_stock_1sigma_and_missing_fx() -> None:
    options = [
        # Short Put (negative gamma, positive delta)
        {
            "position_lot_id": "lot-sp",
            "symbol": "NVDA",
            "option_type": "put",
            "side": "short",
            "strike": 100.0,
            "spot": 110.0,
            "dte": 30,
            "contracts_open": 2,
            "multiplier": 100,
            "currency": "USD",
            "implied_volatility": 0.45,
        },
        # Long Put protective leg (positive gamma, negative delta)
        {
            "position_lot_id": "lot-lp",
            "symbol": "NVDA",
            "option_type": "put",
            "side": "long",
            "strike": 90.0,
            "spot": 110.0,
            "dte": 30,
            "contracts_open": 1,
            "multiplier": 100,
            "currency": "USD",
            "implied_volatility": 0.48,
        },
    ]
    stocks = [{"symbol": "NVDA", "currency": "USD", "shares": 100, "spot": 110.0}]

    # With FX -> both currency totals and CNY totals available
    res = compute_portfolio_greeks_and_stress(
        account="lx",
        market="US",
        source_mode="live_read",
        option_positions=options,
        stock_positions=stocks,
        rv_by_symbol={"NVDA": 0.40},
        fx_rates={"USDCNY": 7.2},
    )
    assert res["coverage_status"] == "complete"
    assert res["known_subset_only"] is False
    assert res["fx_status"] == "available"
    assert res["totals_cny"] is not None
    assert res["stress_grid_cny"] is not None
    # Zero-shock cell MUST be exactly 0.0 (zero-shock European BSM baseline!)
    zero_cell = next(
        c for c in res["stress_grid_by_currency"]["USD"] if c["spot_shock_pct"] == 0.0 and c["vol_shock_pt"] == 0.0
    )
    assert zero_cell["estimated_pnl"] == pytest.approx(0.0)
    # 1σ normalized metrics computed for NVDA
    assert len(res["by_symbol_1sigma"]) == 1
    assert res["by_symbol_1sigma"][0]["symbol"] == "NVDA"
    # Net short gamma triggers negative-Gamma drift warning
    assert any("负 Gamma" in w for w in res["warnings"])

    # Without FX -> retains USD totals, CNY is None + fx_unavailable
    res_no_fx = compute_portfolio_greeks_and_stress(
        account="lx",
        market="US",
        source_mode="live_read",
        option_positions=options,
        stock_positions=stocks,
        rv_by_symbol={"NVDA": 0.40},
        fx_rates=None,
    )
    assert res_no_fx["fx_status"] == "fx_unavailable"
    assert res_no_fx["totals_cny"] is None
    assert "USD" in res_no_fx["totals_by_currency"]
    text = render_portfolio_greeks_stress_text(res_no_fx)
    assert "fx_unavailable" in text


def test_frozen_run_missing_long_leg_or_rv_sets_known_subset_only(tmp_path: Path) -> None:
    run_id = "run-frozen-1"
    acct_dir = tmp_path / "output_runs" / run_id / "accounts" / "lx"
    state_dir = acct_dir / "state"
    state_dir.mkdir(parents=True)
    # Two open options: one short put (has quote in close_advice.csv) and one long put (NO quote in frozen run!)
    (state_dir / "option_positions_context.json").write_text(
        json.dumps(
            {
                "generated_at_utc": "2026-12-02T15:00:00Z",
                "open_positions_min": [
                    {
                        "lot_id": "lot-short",
                        "symbol": "NVDA",
                        "option_type": "put",
                        "side": "short",
                        "strike": 100.0,
                        "expiration_ymd": "2026-12-18",
                        "contracts_open": 1,
                        "multiplier": 100,
                        "currency": "USD",
                    },
                    {
                        "lot_id": "lot-long",
                        "symbol": "NVDA",
                        "option_type": "put",
                        "side": "long",
                        "strike": 90.0,
                        "expiration_ymd": "2026-12-18",
                        "contracts_open": 1,
                        "multiplier": 100,
                        "currency": "USD",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    (acct_dir / "close_advice.csv").write_text(
        "symbol,option_type,expiration,strike,spot,dte,implied_volatility,delta,gamma,theta,vega\n"
        "NVDA,put,2026-12-18,100,110,16,0.40,-0.25,0.02,-0.08,0.10\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "config.us.json"
    cfg_path.write_text(json.dumps({"accounts": {"lx": {}}}), encoding="utf-8")

    res = query_portfolio_greeks_stress(
        account="lx",
        config_key="us",
        source_mode="frozen_run",
        run_id=run_id,
        base_dir=tmp_path,
        config_loader=lambda **_kw: (cfg_path, {"accounts": {"lx": {}}}),
    )
    assert res["source_mode"] == "frozen_run"
    assert res["coverage_status"] == "partial"
    assert res["known_subset_only"] is True
    reasons = {item["reason"] for item in res["unavailable_positions"]}
    assert "option_quote_iv_or_contract_evidence_unavailable" in reasons
    assert "frozen_run_portfolio_context_missing" in reasons


def test_deep_itm_american_put_flags_model_caveat() -> None:
    res = compute_portfolio_greeks_and_stress(
        account="lx",
        market="US",
        option_positions=[
            {
                "position_lot_id": "lot-deep",
                "symbol": "NVDA",
                "option_type": "put",
                "side": "short",
                "strike": 120.0,
                "spot": 90.0,  # 25% ITM -> American early exercise caveat!
                "dte": 2,  # near expiry caveat!
                "contracts_open": 1,
                "multiplier": 100,
                "currency": "USD",
                "implied_volatility": 0.50,
            }
        ],
        rv_by_symbol={"NVDA": 0.45},
    )
    assert res["american_model_caveat"] is True
    assert len(res["american_model_caveat_reasons"]) >= 2


def test_partial_provider_greeks_fallback_and_multi_currency_fx_rules() -> None:
    res = compute_portfolio_greeks_and_stress(
        account="  SY ",
        market=" us ",
        source_mode="live_read",
        stock_positions=[
            {"symbol": "nvda", "currency": "usd", "shares": 100, "spot": 110.0},
            {"symbol": "0700.hk", "currency": "hkd", "shares": -200, "last_price": 400.0},
            {"symbol": "600519.SH", "currency": "cny", "shares": 10, "spot": 1500.0},
        ],
        option_positions=[
            {
                "position_lot_id": "lot-partial-greeks",
                "symbol": "NVDA",
                "option_type": "call",
                "side": "short",
                "strike": 100.0,
                "spot": 110.0,
                "dte": 20,
                "contracts_open": 1,
                "multiplier": 100,
                "currency": "USD",
                "implied_volatility": 0.40,
                "delta": 0.72,
                "gamma": None,
                "theta": -0.15,
                "vega": "bad",
            },
            {
                "lot_id": "lot-long-offset",
                "symbol": "NVDA",
                "option_type": "call",
                "side": "long",
                "strike": 120.0,
                "spot": 110.0,
                "dte": 20,
                "contracts": 1,
                "multiplier": 100,
                "currency": "USD",
                "iv": 0.42,
                "delta": 0.30,
                "gamma": 0.02,
                "theta": -0.06,
                "vega": 0.14,
            },
        ],
        rv_by_symbol={"NVDA": "0.40", "0700.HK": 0.30, "600519.SH": 0.25},
        fx_rates={"USDCNY": 7.2, "HKDCNY": 0.92},
    )
    assert res["account"] == "sy"
    assert res["market"] == "US"
    assert res["coverage_status"] == "complete"
    assert res["known_subset_only"] is False
    assert res["fx_status"] == "available"
    assert res["fx_rates_used"] == {"CNYCNY": 1.0, "HKDCNY": 0.92, "USDCNY": 7.2}
    assert res["totals_cny"] is not None
    assert res["stress_grid_cny"] is not None
    # Net USD delta notional: stock (+11000) + short call (-100*0.72*110=-7920) + long call (+100*0.30*110=+3300) = 6380
    assert res["totals_by_currency"]["USD"]["net_delta_notional"] == pytest.approx(6380.0, abs=1e-4)
    # Provider theta (-100*-0.15 + 100*-0.06 = +9.0) used over BSM fallback
    assert res["totals_by_currency"]["USD"]["net_theta_daily"] == pytest.approx(9.0, abs=1e-4)
    # Zero shock must remain 0 across every currency and CNY aggregate
    for ccy in ("CNY", "HKD", "USD"):
        zero_cell = next(
            c for c in res["stress_grid_by_currency"][ccy] if c["spot_shock_pct"] == 0.0 and c["vol_shock_pt"] == 0.0
        )
        assert zero_cell["estimated_pnl"] == 0.0
    zero_cny = next(
        c for c in res["stress_grid_cny"] if c["spot_shock_pct"] == 0.0 and c["vol_shock_pt"] == 0.0
    )
    assert zero_cny["estimated_pnl_cny"] == 0.0

    # Missing one currency's FX rate suppresses CNY totals while keeping available rates & per-currency totals
    res_partial_fx = compute_portfolio_greeks_and_stress(
        account="sy",
        stock_positions=[
            {"symbol": "NVDA", "currency": "USD", "shares": 10, "spot": 100.0},
            {"symbol": "0700.HK", "currency": "HKD", "shares": 100, "spot": 400.0},
        ],
        rv_by_symbol={"NVDA": 0.40, "0700.HK": 0.30},
        fx_rates={"USDCNY": 7.2},
    )
    assert res_partial_fx["fx_status"] == "fx_unavailable"
    assert res_partial_fx["fx_rates_used"] == {"USDCNY": 7.2}
    assert res_partial_fx["totals_cny"] is None
    assert res_partial_fx["stress_grid_cny"] is None
    assert set(res_partial_fx["totals_by_currency"]) == {"HKD", "USD"}


def test_missing_rv_invalid_positions_unavailable_ordering_and_dte_zero_boundary() -> None:
    res = compute_portfolio_greeks_and_stress(
        account="lx",
        market="US",
        unavailable_positions_seed=[{"asset_class": "stock", "reason": "seed_first"}],
        stock_positions=[
            {"symbol": "BAD", "currency": "USD", "shares": 0, "spot": 100.0},
            {"symbol": "NO_RV_STK", "currency": "USD", "shares": 10, "spot": 50.0},
        ],
        option_positions=[
            {
                "position_lot_id": "lot-invalid",
                "symbol": "NVDA",
                "option_type": "put",
                "side": "short",
                "currency": "USD",
                "contracts_open": 1,
                "multiplier": 100,
                "spot": 100.0,
                "strike": 100.0,
                "dte": -1,
                "implied_volatility": 0.40,
            },
            {
                "position_lot_id": "lot-dte0",
                "symbol": "MSFT",
                "option_type": "call",
                "side": "short",
                "currency": "USD",
                "contracts_open": 1,
                "multiplier": 100,
                "spot": 400.0,
                "strike": 350.0,
                "dte": 0,
                "implied_volatility": 0.30,
                "dividend_yield": 0.01,
            },
        ],
        rv_by_symbol={},
        fx_rates={"USDCNY": 7.2},
    )
    assert res["coverage_status"] == "partial"
    assert res["known_subset_only"] is True
    assert res["position_counts"] == {
        "options_total": 2,
        "options_valued": 1,
        "stocks_total": 2,
        "stocks_valued": 1,
    }
    # Preserve exact unavailable ordering: seed -> invalid stock -> missing-RV stock -> invalid option -> missing-RV option
    assert [item["reason"] for item in res["unavailable_positions"]] == [
        "seed_first",
        "stock_spot_or_quantity_unavailable",
        "realized_volatility_unavailable_for_1sigma",
        "option_quote_iv_or_contract_evidence_unavailable",
        "realized_volatility_unavailable_for_1sigma",
    ]
    # Valued legs still contribute to Greeks & stress grid even without RV
    assert res["totals_by_currency"]["USD"]["net_delta_notional"] != 0.0
    assert res["by_symbol_1sigma"] == []
    # DTE=0 ITM dividend call flags both near-expiry and dividend-call caveats
    assert res["american_model_caveat"] is True
    assert any("DTE=0" in r for r in res["american_model_caveat_reasons"])
    assert any("含股息美式 Call" in r for r in res["american_model_caveat_reasons"])

    # All-unavailable vs empty coverage semantics
    empty = compute_portfolio_greeks_and_stress(account="lx")
    assert empty["coverage_status"] == "complete"
    assert empty["known_subset_only"] is False
    assert empty["fx_status"] == "available"
    assert empty["totals_cny"] is None

    all_bad = compute_portfolio_greeks_and_stress(
        account="lx",
        option_positions=[{"position_lot_id": "bad", "symbol": "NVDA", "option_type": "put", "currency": "USD"}],
    )
    assert all_bad["coverage_status"] == "unavailable"
    assert all_bad["known_subset_only"] is True
