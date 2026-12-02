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
