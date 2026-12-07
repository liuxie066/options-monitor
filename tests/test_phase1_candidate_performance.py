from collections import Counter
from decimal import Decimal, localcontext
from time import perf_counter

import pandas as pd
import pytest

from domain.domain import engine, short_vol_assessment, strategy_core
from domain.domain.engine import candidate_engine
from domain.domain.portfolio_assignment_scenario import project_non_option_assignment_assets
from src.application import sell_put_cash
from src.application.sell_put_strategy_risk import enrich_and_filter_sell_put_underwriting
from src.application.short_vol_risk_context import build_portfolio_risk_context
from src.infrastructure.exchange_rates import CurrencyConverter, ExchangeRates
from test_assignment_position_sizing import evidence, option
from test_candidate_engine_contract import _policy_row
from test_sell_put_cash_total_cny import _usd_cny_portfolio_ctx
from test_strategy_core import VALID

CONVERTER = CurrencyConverter(ExchangeRates())


def _risk_context(valuation, positions):
    return build_portfolio_risk_context(
        portfolio_ctx={
            "position_sizing_evidence": valuation,
            "option_ctx": {
                "context_status": "available",
                "decision_snapshot_status": "trusted",
                "assignment_positions": positions,
            },
        },
        exchange_rate_converter=CONVERTER,
        prepare_for_candidates=True,
    )


@pytest.mark.parametrize("precision", [12, 28])
@pytest.mark.parametrize("mode", ["put", "call"])
def test_prepared_assignment_preserves_decimal_rounding_and_failure_order(precision, mode):
    valuation = evidence(cash=Decimal("9000.004999"), price=Decimal("10.00000009"))
    existing = [option(mode, strike=Decimal("9.99999999973")) for _ in range(7)]
    rows = [
        ({}, Decimal("0.000001")),
        ({"strike": None}, Decimal("0.000001")),
        ({"multiplier": False}, Decimal("0.000001")),
        ({"broker": "长桥"}, None),
        ({"currency": "USD"}, Decimal("0.000001")),
        ({"symbol": "AAPL"}, Decimal("0.000001")),
    ]
    with localcontext(prec=precision):
        risk = _risk_context(valuation, existing)
        for fields, premium in rows:
            candidate = {**option(mode), **fields}
            same_symbol_positions = [p for p in existing if p["symbol"] == candidate["symbol"]]
            result = project_non_option_assignment_assets(
                accounts=["lx"], portfolio_evidence=valuation,
                option_positions=[*same_symbol_positions, candidate], candidate_net_premium_cny=premium,
            )
            actual = short_vol_assessment.portfolio_concentration_fields(
                {**candidate, "net_income_cny": premium}, mode=mode, risk_ctx=risk,
            )
            expect_nav = result["net_assets_cny"]
            expect_weight = result["weight_of_net_assets_by_symbol"].get(candidate["symbol"], "0")
            assert actual["portfolio_nav_after_candidate_assignment_cny"] == (
                float(expect_nav) if expect_nav is not None else None
            )
            assert actual["symbol_concentration_after"] == (
                float(expect_weight) if expect_weight is not None and not result["unavailable_reasons"] else None
            )
            assert actual["concentration_unavailable_reason"] == (
                ";".join(result["unavailable_reasons"]) or None
            )


def test_prepared_assignment_uses_unrounded_net_at_half_cent_boundary():
    valuation = evidence(cash=Decimal("9000.004"))
    risk = _risk_context(valuation, [option("put", strike=10)])
    row = {**option("put", strike=10), "net_income_cny": Decimal("0.001")}
    result = short_vol_assessment.portfolio_concentration_fields(row, mode="put", risk_ctx=risk)
    assert result["portfolio_nav_after_existing_assignments_cny"] == 10000.00
    assert result["portfolio_nav_after_candidate_assignment_cny"] == 10000.01


def test_assignment_batch_benchmark_reuses_one_projection_per_symbol_and_mode(monkeypatch):
    valuation = evidence()
    cash_holding = valuation["holdings"][0]
    valuation["holdings"].extend({**cash_holding, "quantity": 1, "market_value_cny": 1} for _ in range(500))
    positions = [option("put", strike=9) for _ in range(30)]
    rows = [{**option("put", strike=9 + i / 100), "net_income_cny": 50} for i in range(200)]
    calls = Counter()

    def count(name):
        original = getattr(short_vol_assessment, name)

        def wrapper(*args, **kwargs):
            calls[name] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(short_vol_assessment, name, wrapper)

    count("_prepare_symbol_assignment")
    started = perf_counter()
    risk = _risk_context(valuation, positions)
    actual = [
        short_vol_assessment.portfolio_concentration_fields(row, mode="put", risk_ctx=risk) for row in rows
    ]
    prepared_time = perf_counter() - started
    started = perf_counter()
    direct = [
        project_non_option_assignment_assets(
            accounts=["lx"], portfolio_evidence=valuation, option_positions=[*positions, row],
            candidate_net_premium_cny=row["net_income_cny"],
        )
        for row in rows
    ]
    direct_time = perf_counter() - started

    assert calls == {"_prepare_symbol_assignment": 1}
    assert [result["symbol_concentration_after"] for result in actual] == [
        float(result["weight_of_net_assets_by_symbol"]["NVDA"]) for result in direct
    ]
    print(f"200 assignments: prepared {prepared_time:.4f}s, full after-projection {direct_time:.4f}s")


def test_bulk_cash_matches_scalar_floor_and_skipped_positive_fx(monkeypatch):
    calls = Counter()
    for name in ("compute_sell_put_effective_cash", "normalize_cash_secured_total_by_ccy",
                 "normalize_cash_secured_by_symbol_by_ccy", "sell_put_cash_context_unavailable_reason"):
        owner = strategy_core if name == "compute_sell_put_effective_cash" else sell_put_cash

        def wrapper(*args, _name=name, _original=getattr(owner, name), **kwargs):
            calls[_name] += 1
            return _original(*args, **kwargs)
        monkeypatch.setattr(owner, name, wrapper)

    portfolio = _usd_cny_portfolio_ctx(
        cash_by_currency={"USD": 0.5, "CNY": 10.0},
        option_ctx={
            "decision_snapshot_status": "trusted",
            "cash_secured_by_symbol_by_ccy": {},
            "cash_secured_total_by_ccy": {},
        },
    )
    candidates = pd.DataFrame([
        {"strike": strike, "multiplier": multiplier, "currency": "USD"}
        for strike, multiplier in ((0.1, 1), (0.5, 1), (0.6, 1), (0.1, True), (0.1, 1.1))
    ], index=[10, 20, 30, 40, 50])
    output = sell_put_cash.enrich_sell_put_candidates_with_cash(
        df_labeled=candidates, symbol="NVDA", portfolio_ctx=portfolio,
        exchange_rate_converter=CONVERTER,
    )
    assert output["max_new_contracts"].tolist() == [4, 1, 0, 0, 0]
    assert output["cash_fx_status"].tolist() == [
        "known_cash_only_cross_currency_fx_unavailable:CNY",
        "known_cash_only_cross_currency_fx_unavailable:CNY",
        "cross_currency_cash_fx_unavailable:CNY", pd.NA, pd.NA,
    ]
    assert output["cash_free_effective_native"].tolist() == [0.5, 0.5, pd.NA, pd.NA, pd.NA]
    assert output["cash_free_effective_native"].dtype == object
    assert output["max_new_contracts"].dtype == "int64"
    assert calls == {
        "compute_sell_put_effective_cash": 2, "normalize_cash_secured_total_by_ccy": 1,
        "normalize_cash_secured_by_symbol_by_ccy": 1, "sell_put_cash_context_unavailable_reason": 1,
    }


def test_baseline_strategy_evaluates_earnings_and_quote_evidence_once(monkeypatch):
    calls = Counter()
    for name in ("_evaluate_earnings_policy_evidence", "evaluate_option_quote_integrity"):
        def wrapper(*args, _name=name, _original=getattr(candidate_engine, name), **kwargs):
            calls[_name] += 1
            return _original(*args, **kwargs)
        monkeypatch.setattr(candidate_engine, name, wrapper)
    strategy = strategy_core.resolve_strategy(mode="put", config=strategy_core.InsuranceUnderwritingConfig())
    strategy_core.evaluate_candidate_decision(_policy_row(), strategy=strategy)
    case = VALID[0]
    engine.calculate_opening_candidate_metrics(case["row"], mode=case["mode"], now_utc=case["now_utc"])
    assert calls == {"_evaluate_earnings_policy_evidence": 1, "evaluate_option_quote_integrity": 1}


def test_strategy_identity_cache_preserves_nested_copy_isolation(monkeypatch):
    original = strategy_core.implementation_policy_hash
    calls = []

    def counting_hash(identity):
        calls.append(identity["template"])
        return original(identity)

    monkeypatch.setattr(strategy_core, "implementation_policy_hash", counting_hash)
    strategy = strategy_core.resolve_strategy(mode="put", config=strategy_core.InsuranceUnderwritingConfig())
    first = strategy.identity
    first["scope"]["account"] = "corrupted"
    first["effective_parameters"]["min_net_income"] = 0
    first["strike_inputs"]["min_strike"] = 1000
    assert strategy.identity["scope"]["account"] is None
    assert strategy.identity["effective_parameters"]["min_net_income"] == 50.0
    assert strategy.identity["strike_inputs"]["min_strike"] is None
    assert calls == ["csp_baseline"]

def test_underwriting_keeps_the_schema_when_every_candidate_is_rejected():
    source = pd.DataFrame([_policy_row(max_new_contracts=0)], index=[12])
    decisions = []
    result = enrich_and_filter_sell_put_underwriting(
        df_labeled=source, symbol="NVDA",
        sell_put_cfg={"strategy": "insurance_underwriting"},
        portfolio_ctx=None, exchange_rate_converter=CONVERTER,
        decision_sink_fn=decisions.extend,
    )
    assert result.empty
    assert result.columns.tolist()[:len(source.columns)] == source.columns.tolist()
    assert result["policy_min_dte"].dtype == "float64"
    assert result["concentration_evaluable"].dtype == object
    assert len(decisions) == 1 and not decisions[0]["opening_decision"]["accepted"]
