from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import datetime
import json
import math
from pathlib import Path

import pytest
from candidate_evidence_helpers import delta_evidence

from domain.domain.strategy_core import (
    __version__, CallCapacityInputs, CurrencyConverter, ExchangeRates, InsuranceUnderwritingConfig,
    PutCapacityInputs, ShortVolPortfolioContext, calculate_constraints, calculate_metrics,
    evaluate_candidates, resolve_strategy, runtime_identity,
)
from domain.domain.engine.candidate_engine import CandidateCalculationError
from domain.domain.currency_conversion import enrich_short_vol_contract_cny_fields

BASELINE = json.loads((Path(__file__).parent / "fixtures/strategy_core_baseline.json").read_text())
VALID = [case for case in BASELINE["cases"] if "metrics" in case]
RATES = ExchangeRates(0.14, 0.920000046)
CONVERTER = CurrencyConverter(RATES)
UNKNOWN = ShortVolPortfolioContext(None, {}, {}, None)


def _check_put_payoff(metrics, case):
    expected = case["metrics"]
    assert metrics.pop("max_loss_per_contract") == expected["net_cash_basis"]
    assert metrics.pop("max_loss_per_share") == expected["breakeven"]
    assert metrics.pop("max_profit_per_contract") == expected["net_income"]
    assert metrics.pop("max_profit_per_share") == round(expected["net_income"] / case["row"]["multiplier"], 6)


@pytest.mark.parametrize("case", BASELINE["cases"], ids=lambda case: case["name"])
def test_independent_old_source_baseline(case):
    before = deepcopy(case)
    kwargs = dict(mode=case["mode"], avg_cost=case["avg_cost"], now_utc=datetime.fromisoformat(case["now_utc"]),
                  exchange_rates=ExchangeRates(**case["rates"]))
    if "error" in case:
        with pytest.raises(CandidateCalculationError) as exc:
            calculate_metrics(case["row"], **kwargs)
        expected = deepcopy(case["error"])
        # Preserve the frozen oracle while requiring the new exact reason.
        if case["name"].endswith("-stale"):
            expected["metric_value"]["reason_code"] = "option_snapshot_stale"
        assert exc.value.to_payload() == expected
    else:
        metrics = calculate_metrics(case["row"], **kwargs)
        assert metrics.pop("quote_integrity_mode") == "v2"
        assert metrics.pop("half_spread_cost") == pytest.approx(
            ((case["row"]["ask"] - case["row"]["bid"]) / 2.0) * case["row"]["multiplier"],
            abs=1e-5,
        )
        metrics.pop("half_spread_cost_cny", None)
        if case["mode"] == "call":
            assert metrics.pop("net_sale_price") == round(
                case["row"]["strike"] + case["metrics"]["net_income"] / case["row"]["multiplier"], 6,
            )
        else:
            _check_put_payoff(metrics, case)
            loss = case["metrics"]["net_cash_basis"]
            expected_cny = loss / 0.14 if case["row"]["currency"] == "USD" else loss * 0.920000046
            assert metrics.pop("max_loss_per_contract_cny") == round(expected_cny, 6)
        assert metrics == {**case["metrics"], **case["cny_fields"]}
        strategy = resolve_strategy(mode=case["mode"], config=InsuranceUnderwritingConfig(max_abs_delta=None))
        result = evaluate_candidates([case["policy_row"]], strategy=strategy)
        expected = deepcopy(case["decision"])
        expected["fields"]["policy_max_abs_delta"] = None
        expected["opening_decision"]["normalized_input"]["policy_max_abs_delta"] = None
        assert result["decisions"] == [expected]
        assert len(result["accepted"]) == int(case["decision"]["accepted"])
    assert case == before


@pytest.mark.parametrize("case", BASELINE["fx"])
def test_exact_fx_arithmetic_and_compatibility(case):
    from src.infrastructure.exchange_rates import CurrencyConverter as OldConverter, ExchangeRates as OldRates
    assert OldConverter is CurrencyConverter
    assert OldRates is ExchangeRates
    assert CONVERTER.convert(case["amount"], from_ccy=case["from"], to_ccy=case["to"]).hex() == float(case["result"]).hex()


@pytest.mark.parametrize("value", [None, float("nan"), 0.0, 123.4567890123])
def test_supplement_keeps_independent_missing_rules(value):
    row = {**VALID[2]["policy_row"], "net_income_cny": value, "option_contract_point_value_cny": value,
           "covered_notional_cny": value, "avg_cost": 100.0}
    fields = enrich_short_vol_contract_cny_fields(row, exchange_rate_converter=CONVERTER)
    missing = value is None or value != value
    assert fields == (VALID[2]["cny_fields"] if missing else {})
    result = calculate_constraints(row, mode="call", risk_ctx=UNKNOWN, exchange_rate_converter=CONVERTER)
    # setdefault must not fill present None/NaN, unlike the income/point fields.
    assert result["covered_notional_cny"] == (None if missing else value)
    assert row["covered_notional_cny"] is value
    assert result["effective_min_strike"] == 110


def test_cc_cost_and_spot_floor_and_missing_fx():
    row = {**VALID[2]["row"], "avg_cost": 120}
    result = calculate_constraints(row, mode="call", risk_ctx=UNKNOWN, exchange_rate_converter=CONVERTER)
    assert result["effective_min_strike"] == 120 * 1.02
    assert result["covered_notional_cny"] == 110 * 100 / 0.14
    result = calculate_constraints(row, mode="call", risk_ctx=UNKNOWN, exchange_rate_converter=CurrencyConverter(ExchangeRates()))
    assert result["covered_notional_cny"] is None
    assert not result["concentration_evaluable"]
    c = VALID[0]
    m0 = calculate_metrics(c["row"], mode="put", now_utc=datetime.fromisoformat(c["now_utc"]))
    assert m0.pop("quote_integrity_mode") == "v2"
    m0.pop("half_spread_cost")
    _check_put_payoff(m0, c)
    assert m0 == c["metrics"]


@pytest.mark.parametrize("now", [None, "2026-08-06T15:00:00Z", datetime(2026, 8, 6)])
def test_clock_is_explicit_and_aware(now):
    with pytest.raises(ValueError, match="timezone-aware"):
        calculate_metrics(VALID[0]["row"], mode="put", now_utc=now)


@pytest.mark.parametrize("cost", [None, 0, float("nan"), True], ids=['None', '0', 'nan', 'True'])
def test_cc_requires_resolved_cost(cost):
    with pytest.raises(ValueError, match="avg_cost"):
        calculate_metrics(VALID[2]["row"], mode="call", avg_cost=cost, now_utc=datetime.fromisoformat(VALID[2]["now_utc"]))


@pytest.mark.parametrize("changes", [
    {"strategy": "legacy"},
    {"min_dte": 1.5}, {"max_spread_ratio": -1},
    {"min_strike": 100, "max_strike": 90}, {"min_annualized_return": 2}, {"min_net_income": None},
], ids=['changes2', 'changes4', 'changes6', 'changes7', 'changes8', 'changes9'])
def test_invalid_policy_fails_before_hashing(changes):
    with pytest.raises(ValueError):
        resolve_strategy(mode="put", config=replace(InsuranceUnderwritingConfig(), **changes))


@pytest.mark.parametrize("value", [True, 0, "1.20", float("nan"), float("inf")], ids=['True', '0', '1.20', 'nan', 'inf'])
def test_cost_multiplier_rejected_at_resolution_and_transport(value):
    from domain.domain.engine import rank_candidate_rows
    from domain.domain.strategy_core import validate_strategy_identity
    from domain.domain.strategy_identity import strategy_policy_hash

    cfg = InsuranceUnderwritingConfig(min_dte=7, max_dte=60)
    with pytest.raises(ValueError, match="min_strike_cost_multiplier"):
        resolve_strategy(mode="call", config=replace(cfg, min_strike_cost_multiplier=value))
    identity = resolve_strategy(mode="call", config=cfg).identity
    identity["effective_parameters"]["min_strike_cost_multiplier"] = value
    if not isinstance(value, float) or math.isfinite(value):
        identity["effective_policy_hash"] = strategy_policy_hash(identity["effective_parameters"], identity["ranking_profile"])
    for consume in (validate_strategy_identity, lambda row, **kw: rank_candidate_rows([row], **kw)):
        with pytest.raises(ValueError):
            consume({"strategy_core": identity}, mode="call")


def test_cc_cost_multiplier_identity_is_frozen_custom_and_restorable():
    from domain.domain.strategy_core import validate_strategy_identity
    from domain.domain.strategy_identity import strategy_policy_hash

    baseline = resolve_strategy(mode="call", config=InsuranceUnderwritingConfig(min_dte=7, max_dte=60, max_abs_delta=.35))
    custom = replace(baseline, config=replace(baseline.config, min_strike_cost_multiplier=1.20))
    assert baseline.config.min_strike_cost_multiplier == 1.02
    assert baseline.identity["policy_kind"] == "baseline"
    assert custom.identity["policy_kind"] == "custom"
    assert custom.identity["effective_policy_hash"] != baseline.identity["effective_policy_hash"]
    with pytest.raises(FrozenInstanceError):
        custom.config.min_strike_cost_multiplier = 1.02
    for strategy in (baseline, custom):
        assert validate_strategy_identity({"strategy_core": strategy.identity}, mode="call") == strategy
    incomplete = baseline.identity
    incomplete["effective_parameters"].pop("min_strike_cost_multiplier")
    incomplete["effective_policy_hash"] = strategy_policy_hash(incomplete["effective_parameters"], incomplete["ranking_profile"])
    with pytest.raises(ValueError):
        validate_strategy_identity({"strategy_core": incomplete}, mode="call")


def test_policy_identity_and_immutability():
    strategy = resolve_strategy(mode="put", config=InsuranceUnderwritingConfig(
        min_dte=7, max_dte=60, max_abs_delta=.35), account="lx", market="us")
    assert strategy.identity["policy_kind"] == "baseline"
    wider_delta = replace(strategy, config=replace(strategy.config, max_abs_delta=.40))
    assert wider_delta.identity["policy_kind"] == "custom"
    assert wider_delta.identity["effective_policy_hash"] != strategy.identity["effective_policy_hash"]
    assert strategy.identity["template_version"] == __version__
    assert strategy.identity["scope"] == {"account": "lx", "market": "us", "mode": "put"}
    with pytest.raises(FrozenInstanceError):
        strategy.config.min_net_income = 0
    with pytest.raises(FrozenInstanceError):
        strategy.account = "sy"
    other = replace(strategy, config=replace(strategy.config, min_net_income=51))
    assert other.identity["policy_kind"] == "custom"
    assert other.identity["effective_policy_hash"] != strategy.identity["effective_policy_hash"]
    with pytest.raises(ValueError):
        replace(strategy, mode="call", ranking_profile="concentration_first")
    with pytest.raises(ValueError):
        replace(strategy, ranking_profile="without_concentration")
    with pytest.raises(ValueError, match="account"):
        evaluate_candidates([{**VALID[0]["policy_row"], "account": "sy"}], strategy=strategy)
    assert runtime_identity() == {"mode": "source", "core_version": __version__, "build_digest": None}


def test_complete_passes_and_representatives_and_experimental_order():
    base = {**VALID[0]["policy_row"], **delta_evidence()}
    rows = [
        {**base, "symbol": symbol, "contract_symbol": f"{symbol}-{n}", "symbol_concentration_after": concentration,
         "period_net_return_on_cash_basis": ret, "net_assignment_discount_pct": discount}
        for symbol, concentration, ret in (("NVDA", 0.8, 0.03), ("AMD", 0.1, 0.02))
        for n, discount in ((1, 0.10), (2, 0.09))
    ]
    rows.append({**base, "contract_symbol": "rejected", "net_income_cny": 0})
    original = deepcopy(rows)
    strategy = resolve_strategy(mode="put", config=InsuranceUnderwritingConfig())
    default = evaluate_candidates(rows, strategy=strategy)
    experiment = evaluate_candidates(rows, strategy=replace(strategy, ranking_profile="concentration_first"))
    enriched = evaluate_candidates([
        {**row, "max_loss_per_contract": 10000, "max_loss_nav_pct_per_contract": 2 / (i + 1)}
        for i, row in enumerate(rows)
    ], strategy=strategy)
    assert enriched["identity"]["effective_policy_hash"] == default["identity"]["effective_policy_hash"]
    assert [d["accepted"] for d in enriched["decisions"]] == [d["accepted"] for d in default["decisions"]]
    for key in ("accepted", "representatives"):
        assert [r["contract_symbol"] for r in enriched[key]] == [r["contract_symbol"] for r in default[key]]
    assert len(default["decisions"]) == 5
    assert len(default["accepted"]) == 4
    assert [r["contract_symbol"] for r in default["representatives"]] == ["NVDA-1", "AMD-1"]
    assert [r["contract_symbol"] for r in experiment["representatives"]] == ["AMD-1", "NVDA-1"]
    assert rows == original
    assert evaluate_candidates(rows, strategy=strategy) == default


@pytest.mark.parametrize("mode", ["put", "call"])
def test_missing_earnings_stays_a_decision(mode):
    row = deepcopy(next(c["policy_row"] for c in VALID if c["mode"] == mode))
    row["earnings_evidence_status"] = "unavailable"
    result = evaluate_candidates([row], strategy=resolve_strategy(mode=mode, config=InsuranceUnderwritingConfig()))
    assert not result["accepted"]
    assert not result["decisions"][0]["accepted"]


def test_real_capacity_owners_and_unavailable_facts():
    row = VALID[0]["row"]
    facts = PutCapacityInputs((("USD", 12000), ("CNY", 10000)), (("USD", 1000),))
    result = calculate_constraints(row, mode="put", risk_ctx=UNKNOWN, exchange_rate_converter=CONVERTER, capacity_inputs=facts)
    assert result["put_cash_free"] == 11000 + 10000 * 0.14
    assert result["max_new_contracts"] == 1
    blocked = calculate_constraints(row, mode="put", risk_ctx=UNKNOWN, exchange_rate_converter=CONVERTER,
                                    capacity_inputs=replace(facts, unavailable_reason="collateral_unavailable"))
    assert blocked["put_cash_free"] is None
    assert blocked["max_new_contracts"] == 0
    missing = calculate_constraints(row, mode="put", risk_ctx=UNKNOWN, exchange_rate_converter=CurrencyConverter(ExchangeRates()),
                                    capacity_inputs=PutCapacityInputs((("HKD", 100000),), fx_status="stale"))
    assert not missing["put_cash_capacity_available"]
    assert "fx_stale" in missing["put_cash_capacity_reason"]
    call = calculate_constraints(VALID[2]["row"], mode="call", risk_ctx=UNKNOWN, exchange_rate_converter=CONVERTER,
                                 capacity_inputs=CallCapacityInputs(200, 200, 100))
    assert call["covered_contracts_available"] == 1
    assert call["shares_available_for_cover"] == 100


def test_concentration_delegation_with_frozen_portfolio_and_no_mutation():
    from test_portfolio_concentration_fields import candidate, context
    ctx = context()
    before = deepcopy(ctx)
    result = calculate_constraints(candidate(), mode="put", risk_ctx=ctx, exchange_rate_converter=CONVERTER)
    assert result["symbol_concentration_current"] == 0.1
    assert result["symbol_concentration_after"] == round(2000 / 10250, 6)
    assert ctx == before


def test_capacity_preserves_scan_floor_division_at_float_boundary():
    result = calculate_constraints(
        {"strike": 0.001, "multiplier": 100, "currency": "USD", "symbol": "NVDA"},
        mode="put", risk_ctx=UNKNOWN, exchange_rate_converter=CONVERTER,
        capacity_inputs=PutCapacityInputs((("USD", 1.0),)),
    )
    assert result["max_new_contracts"] == 10  # exact Decimal: Decimal("1.0") // Decimal("0.1") == 10


@pytest.mark.parametrize("update,remove,reason", [
    ({"currency": "EUR"}, None, "option_fee_estimate_unavailable"),
    ({}, "snapshot_received_at_utc", "evidence_unavailable"),
])
def test_metrics_reject_missing_fees_or_evidence(update, remove, reason):
    row = {**VALID[0]["row"], **update}
    if remove:
        row.pop(remove)
    with pytest.raises(CandidateCalculationError) as exc:
        calculate_metrics(row, mode="put", now_utc=datetime.fromisoformat(VALID[0]["now_utc"]))
    assert exc.value.to_payload()["rule"] == reason

def test_zero_dte_and_per_symbol_willingness_are_compatible():
    config = InsuranceUnderwritingConfig(min_dte=0, max_dte=60, max_abs_delta=.35)
    assert resolve_strategy(mode="put", config=config).config.min_dte == 0
    baseline = resolve_strategy(mode="put", config=replace(config, min_dte=7))
    bounded = replace(baseline, config=replace(baseline.config, max_strike=100))
    assert bounded.identity["policy_kind"] == "baseline"
    assert bounded.identity["identity_format"] == "strategy_identity.v2"
    assert bounded.identity["effective_policy_hash"] != baseline.identity["effective_policy_hash"]
    assert bounded.identity["strike_inputs"] == {"min_strike": None, "max_strike": 100}
    experiment = replace(baseline, ranking_profile="concentration_first")
    assert experiment.identity["policy_kind"] == "custom"
    assert experiment.identity["effective_policy_hash"] != baseline.identity["effective_policy_hash"]


@pytest.mark.parametrize("floor", ["missing", None, float("nan"), float("inf"), True, "invalid"])
def test_public_cc_evaluation_requires_prepared_constraints(floor):
    case = next(c for c in VALID if c["mode"] == "call" and c["decision"]["accepted"])
    row = {key: value for key, value in deepcopy(case["policy_row"]).items()
           if not key.startswith("policy_") and key != "effective_min_strike"}
    row["avg_cost"] = 130.0
    assert row["strike"] == 120 and row["spot"] == 110
    if floor != "missing":
        row["effective_min_strike"] = floor
    strategy = resolve_strategy(mode="call", config=InsuranceUnderwritingConfig())
    with pytest.raises(ValueError):
        evaluate_candidates([row], strategy=strategy)
    row.pop("effective_min_strike", None)
    prepared = calculate_constraints(row, mode="call", risk_ctx=UNKNOWN,
                                     exchange_rate_converter=CONVERTER, strategy=strategy)
    decision = evaluate_candidates([prepared], strategy=strategy)["decisions"][0]
    assert prepared["effective_min_strike"] == 132.6
    assert not decision["accepted"]
    assert any(reject["reason"] == "call_strike_below_min" and reject["threshold"] == 132.6
               for reject in decision["opening_decision"]["rejects"])


def test_rank_candidates_builtin_modes_empty_guards_and_custom_template_contracts(monkeypatch):
    import sys

    core = sys.modules[resolve_strategy.__module__]

    put_strategy = resolve_strategy(mode="put", config=InsuranceUnderwritingConfig())
    call_strategy = resolve_strategy(mode="call", config=InsuranceUnderwritingConfig())

    # Empty list still enforces strategy mode conflict and template lookup before returning [].
    with pytest.raises(ValueError, match="ranking strategy conflicts with candidate identity"):
        core.rank_candidates([], mode="put", strategy=call_strategy)

    removed_strategy = resolve_strategy(mode="put", config=InsuranceUnderwritingConfig())
    monkeypatch.setattr(core, "_TEMPLATES", {})
    with pytest.raises(ValueError, match="unavailable strategy template"):
        core.rank_candidates([], mode="put", strategy=removed_strategy)
    monkeypatch.undo()

    # Build two valid put rows carrying identical strategy identity.
    base_rows = [
        {
            "symbol": "NVDA",
            "contract_symbol": "NVDA-P-100",
            "strike": 100.0,
            "expiration": "2027-01-15",
            "dte": 21,
            "mid": 2.5,
            "net_credit_cny": 1700.0,
            "annualized_return": 0.25,
            "abs_delta": 0.20,
            "net_delivery_price": 97.5,
            "nested": {"tag": "a"},
            "strategy_identity": put_strategy.identity,
            "strategy_runtime_identity": runtime_identity(),
        },
        {
            "symbol": "NVDA",
            "contract_symbol": "NVDA-P-95",
            "strike": 95.0,
            "expiration": "2027-01-15",
            "dte": 21,
            "mid": 2.0,
            "net_credit_cny": 1350.0,
            "annualized_return": 0.22,
            "abs_delta": 0.15,
            "net_delivery_price": 93.0,
            "nested": {"tag": "b"},
            "strategy_identity": put_strategy.identity,
            "strategy_runtime_identity": runtime_identity(),
        },
    ]

    # Duplicate / missing contract identity rejected.
    with pytest.raises(ValueError, match="duplicate or missing ranking contract identity"):
        core.rank_candidates([base_rows[0], deepcopy(base_rows[0])], mode="put", strategy=put_strategy)
    missing_id = {**deepcopy(base_rows[0]), "contract_symbol": ""}
    with pytest.raises(ValueError, match="duplicate or missing ranking contract identity"):
        core.rank_candidates([missing_id], mode="put", strategy=put_strategy)

    # Builtin consumer modes: read_only borrows originals, only_top (& read_only+only_top) detaches winner.
    borrowed = core.rank_candidates(base_rows, mode="put", strategy=put_strategy, read_only=True)
    assert any(item is base_rows[0] for item in borrowed)
    top_only = core.rank_candidates(base_rows, mode="put", strategy=put_strategy, only_top=True)
    assert len(top_only) == 1 and top_only[0] is not base_rows[0] and top_only[0] is not base_rows[1]
    top_and_ro = core.rank_candidates(
        base_rows, mode="put", strategy=put_strategy, only_top=True, read_only=True
    )
    assert len(top_and_ro) == 1 and top_and_ro[0] is not base_rows[0] and top_and_ro[0] is not base_rows[1]
    detached = core.rank_candidates(base_rows, mode="put", strategy=put_strategy)
    assert all(item is not orig for item in detached for orig in base_rows)

    # JSON deduplication distinguishes bool True vs int 1 when restoring identities.
    restored_seen: list[dict] = []

    def fake_validate(row, *, mode, account=None, market=None):
        return row["fake_id"]

    def fake_restore(identity):
        restored_seen.append(identity)
        return put_strategy

    monkeypatch.setattr(core, "_validated_strategy_identity", fake_validate)
    monkeypatch.setattr(core, "ranking_profile_from_identities", lambda _ids: None)
    monkeypatch.setattr(core, "_restore_strategy", fake_restore)
    core.rank_candidates(
        [
            {**deepcopy(base_rows[0]), "fake_id": {"flag": True}},
            {**deepcopy(base_rows[1]), "fake_id": {"flag": 1}},
        ],
        mode="put",
        strategy=put_strategy,
        read_only=True,
    )
    assert restored_seen == [{"flag": True}, {"flag": 1}]
    monkeypatch.undo()

    # Custom template: equivalent copies pass, in-place mutation fails, and only_top validates full set.
    def _install_custom_rank(rank_fn):
        tpl = core.StrategyTemplate(
            "csp_custom_test", "0.2.1", "put",
            core._no_constraints, core._baseline_evaluate, rank_fn, core._baseline_explain,
        )
        monkeypatch.setitem(core._TEMPLATES, ("csp_custom_test", "0.2.1"), tpl)
        return resolve_strategy(
            mode="put", config=InsuranceUnderwritingConfig(), template_id="csp_custom_test",
        )

    custom_rows = [{k: v for k, v in row.items() if k not in ("strategy_identity", "strategy_runtime_identity")}
                   for row in base_rows]
    equiv_strategy = _install_custom_rank(lambda rows, *, mode, ranking_profile: [deepcopy(rows[1]), deepcopy(rows[0])])
    equiv_top = core.rank_candidates(custom_rows, mode="put", strategy=equiv_strategy, only_top=True)
    assert [row["contract_symbol"] for row in equiv_top] == ["NVDA-P-95"]

    def mutate_rank(rows, *, mode, ranking_profile):
        rows[0]["nested"]["tag"] = "mutated"
        return rows

    mutate_strategy = _install_custom_rank(mutate_rank)
    with pytest.raises(ValueError, match="template mutated frozen facts or configuration"):
        core.rank_candidates(custom_rows, mode="put", strategy=mutate_strategy)

    # only_top=True must still validate the full returned permutation (e.g. dropped second member fails).
    drop_strategy = _install_custom_rank(lambda rows, *, mode, ranking_profile: [rows[0]])
    with pytest.raises(ValueError, match="template ranking changed candidate membership or facts"):
        core.rank_candidates(custom_rows, mode="put", strategy=drop_strategy, only_top=True)
