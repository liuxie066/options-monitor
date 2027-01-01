from collections import Counter
import math
from time import perf_counter

import pandas as pd
import pytest

from conftest import phase2_opening_row
from domain.domain.bsm_lite import _price_grid, bsm_greeks, bsm_implied_vol, bsm_price
from domain.domain import portfolio_greeks_stress as stress
from domain.domain.vol_estimators import evaluate_vol_regime_diagnostics, rolling_20d_rv_cone
from src.application import position_advice_history as history
from src.application.wheel import scanning
from test_position_advice_history import NOW, position, report
from test_vol_estimators import _synthetic_history
from test_wheel_scanning import AS_OF, _call_row, _converter, _eligibility_model, _policy, _scan_call_rows


def test_reference_batch_verifies_one_report_and_one_digest_per_position(tmp_path, monkeypatch):
    pos = position()
    paths = [report(tmp_path / str(i), pos, dte=28 + i) for i in range(8)]
    positions = [{**pos, "input_id": str(i)} for i in range(20)]
    positions[-1]["input_as_of_utc"] = "2026-08-01T12:00:00Z"
    positions.extend([
        {**pos, "input_source": "ledger", "lot_id": "lot-1"},
        {**pos, "input_source": "ledger", "lot_id": "wrong"},
    ])
    calls = Counter()
    for name in ("position_economics_sha256", "read_close_advice_report_snapshot"):
        def wrapped(*args, _name=name, _original=getattr(history, name), **kwargs):
            calls[_name] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(history, name, wrapped)
    kwargs = dict(report_paths=paths, provider="opend", now_utc=NOW)
    start = perf_counter()
    actual = history.find_position_references(positions, **kwargs)
    batch_seconds = perf_counter() - start
    assert calls["read_close_advice_report_snapshot"] == len(paths)
    assert calls["position_economics_sha256"] == len(positions)
    start = perf_counter()
    individual = [history.find_position_reference(pos, **kwargs) for pos in positions]
    single_seconds = perf_counter() - start
    assert actual == individual
    assert actual[0]["reference_report_path"] == str(paths[0])
    assert actual[-3] is None and actual[-2]["position_lot_id"] == "lot-1" and actual[-1] is None
    print(f"{len(positions)} positions: batch {batch_seconds:.5f}s, individual {single_seconds:.5f}s")


@pytest.mark.parametrize("mode", ["call", "put"])
def test_wheel_grant_matrix_evaluates_smaller_quantities_only_for_winner(monkeypatch, mode):
    grants = 20
    model = _eligibility_model(
        mode, shares_remaining=100 * grants, remaining_contracts=grants,
        principal_anchor=10_010 * grants,
    )
    model["assigned_stock_projection"]["_all_assigned_stock_lots"][0]["remaining_stock_cost_basis"] = 10_010 * grants
    rows = [
        phase2_opening_row(
            _call_row(option_type=mode, contract_symbol=f"NVDA-{mode.upper()}-{i}",
                      strike=110 + i if mode == "call" else 99 - i, delta=0.30 if mode == "call" else -0.30)
        )
        for i in range(5)
    ]
    seen = []
    name = f"evaluate_wheel_{mode}_candidate"
    original = getattr(scanning, name)

    def tracked(batch, candidate, policy, fee, contracts):
        seen.append((candidate["contract_symbol"], contracts))
        return original(batch, candidate, policy, fee, contracts)

    monkeypatch.setattr(scanning, name, tracked)
    if mode == "call":
        scan = _scan_call_rows(model, rows)
    else:
        scan = scanning.run_wheel_put_scan(
            model, _policy(), {"frames": {"NVDA": pd.DataFrame(rows)}},
            {"exchange_rate_converter": _converter()}, decision_time_ms=int(AS_OF.timestamp() * 1000),
        )
    ranked = scan["raw_candidates"]["stock-1"]
    assert len(ranked) == len(rows)
    top, *remaining = ranked
    assert len(top["_grant_evaluations"]) == grants
    assert all("_grant_evaluations" not in row for row in remaining)
    assert len(seen) == len(rows) + grants - 1
    assert {code for code, grant in seen if grant < grants} == {top["contract_symbol"]}


@pytest.mark.parametrize("mode", ["call", "put"])
@pytest.mark.parametrize("t", [0.0, 0.005, 0.75])
def test_bsm_grid_reuses_maturity_terms_with_exact_scalar_prices(mode, t):
    kwargs = dict(spot=101.5, strike=100.0, rate=-0.03, dividend_yield=0.01, option_type=mode, t_years=t)
    base, grid = _price_grid(**kwargs, sigma=0.42, shocked_spots=(97.0, 100.0, 110.0), shocked_vols=(0.01, 0.2, 0.7))
    assert base == bsm_price(**kwargs, sigma=0.42) == bsm_greeks(**kwargs, sigma=0.42).price
    for spot, prices in zip((97.0, 100.0, 110.0), grid):
        assert prices == [bsm_price(**{**kwargs, "spot": spot}, sigma=vol) for vol in (0.01, 0.2, 0.7)]
    if t > 0:
        assert bsm_implied_vol(**kwargs, market_price=base) == pytest.approx(0.42, abs=1e-6)


def test_provider_greeks_skip_bsm(monkeypatch):
    leg, unavailable = stress._parse_option_leg({
        "symbol": "NVDA", "option_type": "put", "side": "short", "currency": "USD",
        "contracts_open": 1, "multiplier": 100, "spot": 105, "strike": 100, "dte": 18,
        "implied_volatility": 0.4, "delta": -0.3, "gamma": 0.03, "theta": -0.2, "vega": 0.1,
    })
    assert unavailable is None
    monkeypatch.setattr(stress, "bsm_greeks", lambda **_: pytest.fail("provider Greeks complete"))
    assert stress._resolve_option_greeks(leg, t_years=18 / 365, rate=0.01) == (-0.3, 0.03, -0.2, 0.1)


@pytest.mark.parametrize("size", [79, 80, 271, 272, 1200])
@pytest.mark.parametrize("flat", [False, True])
def test_tail_cone_matches_two_pass_variance_and_percentile(size, flat):
    rows = _synthetic_history(size)
    if flat:
        rows = [{**row, "close": 100.0} for row in rows]
    returns = [math.log(nxt["close"] / prev["close"]) for prev, nxt in zip(rows, rows[1:])]
    vols = []
    for offset in range(len(returns) - 19):
        window = returns[offset:offset + 20]
        mean = sum(window) / 20
        vols.append(math.sqrt(sum((value - mean) ** 2 for value in window) / 19) * math.sqrt(252))
    result = rolling_20d_rv_cone(iter(rows))
    assert result["current_rv_20"] == round(vols[-1], 6)
    assert result["cone_sample_count"] == min(252, len(vols))
    if len(vols) >= 60:
        sample = vols[-252:]
        assert result["rv_percentile_observed"] == round(sum(vol <= sample[-1] for vol in sample) / len(sample), 6)
    else:
        assert result["rv_percentile_observed"] is None
    diagnostics = evaluate_vol_regime_diagnostics(history_rows=iter(rows))
    assert all(diagnostics[key] == value for key, value in result.items())


@pytest.mark.parametrize("elapsed,expected_calls", [(0, 1), (1, 2)])
def test_option_candidates_rechecks_only_when_decision_clock_changes(tmp_path, monkeypatch, elapsed, expected_calls):
    from datetime import timedelta
    from types import SimpleNamespace

    from src.application import option_candidates

    clock = [NOW]
    calls = []
    config = SimpleNamespace(min_dte=1, max_dte=30, min_strike=None, max_strike=None)
    monkeypatch.setattr(option_candidates, "_now", lambda: clock[0])
    monkeypatch.setattr(
        option_candidates, "_prepare",
        lambda query, _context, now: option_candidates.PreparedQuery(query, config, {}, ("local", 1), now.date()),
    )
    monkeypatch.setattr("src.infrastructure.futu_gateway.build_ready_futu_quote_gateway", lambda **_: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("src.application.opend_symbol_fetching.fetch_symbol_request", lambda _request: {"rows": [], "meta": {}})
    monkeypatch.setattr(option_candidates, "_collect_earnings", lambda *args: clock.__setitem__(0, NOW + timedelta(seconds=elapsed)))
    evaluate = option_candidates._evaluate

    def count(*args, **kwargs):
        calls.append(args[4])
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(option_candidates, "_evaluate", count)
    with option_candidates.option_candidates_context(runtime_root=tmp_path):
        result, _, _ = option_candidates.option_candidates_tool({"queries": [{"symbol": "NVDA", "strategy": "short_put"}]})
    assert len(calls) == expected_calls
    assert result["results"][0]["evaluated_at"] == clock[0].isoformat()
