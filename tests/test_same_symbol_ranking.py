"""Ordinary price tiers use frozen group evidence, retaining the complete old order."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from domain.domain.engine.candidate_engine import rank_candidate_rows
from domain.domain.engine.same_symbol_ranking import evaluate_net_delivery_group
from domain.domain.insurance_underwriting import InsuranceUnderwritingConfig
from domain.domain.strategy_core import explain_rank, explain_ranked_candidates, rank_candidates, resolve_strategy
from domain.domain.strategy_identity import implementation_policy_hash, validate_strategy_identity


def _rows(mode, *, market="us", prices=None):
    symbol, currency = ("NVDA", "USD") if market == "us" else ("0700.HK", "HKD")
    strategy = resolve_strategy(mode=mode, account="lx", market=market, config=InsuranceUnderwritingConfig())
    context = {"status": "available", "reason": None, "account": "lx", "market": market,
               "symbol": symbol, "mode": mode, "currency": currency, "prices": [
                   {"lot_id": str(i), "net_price": price} for i, price in enumerate(prices or ([100] if mode == "put" else [110]))]}
    values = [98, 97, 99] if mode == "put" else [112.2, 114.4, 112]
    rows = []
    for name, value, income in zip("ABC", values, [.024, .021, .04]):
        rows.append({"symbol": symbol, "currency": currency, "option_type": mode,
                     "contract_symbol": name, "strike": 100 if mode == "put" else 110,
                     "breakeven" if mode == "put" else "net_sale_price": value,
                     "period_net_return": income, "strategy_core": strategy.identity,
                     "same_symbol_ranking_context": context})
    return rows


def _ids(rows):
    return [row["contract_symbol"] for row in rows]


@pytest.mark.parametrize(('mode', 'market'), [
    pytest.param("call", "hk", id='hk-call'),
])
def test_tiers_preserve_original_order_not_improvement_magnitude(mode, market):
    rows = _rows(mode, market=market)
    before = deepcopy(rows)
    assert _ids(rank_candidates(rows, mode=mode)) == ["A", "B", "C"]
    assert rows == before
    explanations = explain_ranked_candidates(rows, mode=mode)
    assert [explanations[key]["net_delivery_tier"]["priority"] for key in "ABC"] == [True, True, False]
    assert explain_rank(rows[0], mode=mode)["net_delivery_tier"]["priority"] is None


@pytest.mark.parametrize("mode,edge,outside,far", [("call", 112.2, 112.199999, 130)])
def test_inclusive_threshold_no_upper_bound_and_single_strike_distinct_prices(mode, edge, outside, far):
    rows = _rows(mode)
    field = "breakeven" if mode == "put" else "net_sale_price"
    for row, price in zip(rows, [edge, outside, far]):
        row[field] = price
    result = explain_ranked_candidates(rows, mode=mode)
    assert [result[k]["net_delivery_tier"]["qualifies"] for k in "ABC"] == [True, False, True]
    assert _ids(rank_candidates(rows, mode=mode)) == ["C", "A", "B"]


@pytest.mark.parametrize("mode,prices,baseline", [("put", [110, 100], 100)])
def test_extreme_lot_is_baseline_not_first_or_average(mode, prices, baseline):
    rows = _rows(mode, prices=prices)
    assert explain_ranked_candidates(rows, mode=mode)["A"]["net_delivery_tier"]["baseline_net_price"] == baseline


@pytest.mark.parametrize("mode", ["put", "call"])
def test_pr1_missing_other_candidate_changes_actual_priority_not_target_facts(mode):
    rows = [_rows(mode)[i] for i in (0, 2)]
    target = deepcopy(rows[0])
    assert _ids(rank_candidates(rows, mode=mode)) == ["A", "C"]
    rows[1].pop("breakeven" if mode == "put" else "net_sale_price")
    assert _ids(rank_candidates(rows, mode=mode)) == ["C", "A"]
    tier = explain_ranked_candidates(rows, mode=mode)["A"]["net_delivery_tier"]
    assert tier["qualifies"] is True and tier["priority"] is False and tier["applied"] is False
    assert tier["reason"] == "candidate_net_price_missing"
    assert "新档位优先" not in tier["message"]
    assert rows[0] == target


@pytest.mark.parametrize(('mode', 'state'), [
    pytest.param("call", "empty", id='empty-call'),
    pytest.param("call", "missing_price", id='missing_price-call'),
    pytest.param("call", "no_tier", id='no_tier-call'),
    pytest.param("call", "old_context", id='old_context-call'),
    pytest.param("call", "legacy", id='legacy-call'),
])
def test_fallbacks_preserve_old_order_and_distinguish_absence(mode, state):
    rows = _rows(mode)
    old = [{k: v for k, v in row.items() if k not in ("strategy_core", "same_symbol_ranking_context")} for row in rows]
    if state == "empty":
        rows[0]["same_symbol_ranking_context"]["prices"] = []
    elif state == "missing_fee":
        rows[0]["same_symbol_ranking_context"].update(status="unavailable", reason="actual_opening_fee_unavailable")
    elif state == "missing_price":
        rows[0]["same_symbol_ranking_context"]["prices"].append({"lot_id": "bad", "net_price": None})
    elif state == "no_tier":
        for row in rows:
            row["breakeven" if mode == "put" else "net_sale_price"] = 100 if mode == "put" else 110
    elif state in ("old_context", "legacy"):
        for row in rows:
            row.pop("same_symbol_ranking_context")
            if state == "legacy":
                row.pop("strategy_core")
    assert _ids(rank_candidates(rows, mode=mode)) == _ids(rank_candidate_rows(old, mode=mode))
    result = explain_ranked_candidates(rows, mode=mode)["A"]
    if state == "legacy":
        assert "net_delivery_tier" not in result
    else:
        assert result["net_delivery_tier"]["priority"] is False
        assert result["net_delivery_tier"]["reason"] == {
            "empty": "no_positions", "missing_fee": "positions_unavailable", "missing_price": "position_net_price_missing",
            "no_tier": "no_new_tier", "old_context": "positions_unavailable",
        }[state]


def test_no_rebanding_inside_priority_group():
    rows = _rows("put")
    for row, income, discount in zip(rows, [.039, .038, .04], [.1, .2, .05]):
        row.update(period_net_return=income, net_assignment_discount_pct=discount)
    # All were in C's original band: B beats A. Rebanding is not a new rule.
    assert _ids(rank_candidates(rows, mode="put")) == ["B", "A", "C"]


@pytest.mark.parametrize("key,value", [("account", "sy"), ("symbol", "MSFT"), ("currency", "HKD")])
def test_context_scope_conflicts_cannot_be_consumed(key, value):
    rows = _rows("put")
    rows[0]["same_symbol_ranking_context"][key] = value
    for call in (rank_candidates, explain_ranked_candidates):
        with pytest.raises(ValueError, match="conflicts"):
            call(rows, mode="put")


def test_mixed_context_and_policy_rejected():
    rows = deepcopy(_rows("put"))
    rows[1]["same_symbol_ranking_context"] = {**rows[1]["same_symbol_ranking_context"], "prices": []}
    with pytest.raises(ValueError, match="mixed"):
        rank_candidates(rows, mode="put")
    rows = _rows("put")
    rows[1]["strategy_core"]["effective_parameters"]["min_net_delivery_step_pct"] = .03
    rows[1]["strategy_core"]["effective_policy_hash"] = implementation_policy_hash(rows[1]["strategy_core"])
    with pytest.raises(ValueError, match="mixed"):
        rank_candidates(rows, mode="put")


@pytest.mark.parametrize("value", [0, 1, -1, None])
def test_policy_rejects_invalid_step(value):
    with pytest.raises(ValueError):
        resolve_strategy(mode="put", config=replace(InsuranceUnderwritingConfig(), min_net_delivery_step_pct=value))


def test_new_identity_cannot_omit_parameter_or_existing_delta_gate():
    for field in ("min_net_delivery_step_pct", "max_abs_delta"):
        row = _rows("put")[0]
        row["strategy_core"]["effective_parameters"].pop(field)
        row["strategy_core"]["effective_policy_hash"] = implementation_policy_hash(row["strategy_core"])
        with pytest.raises(ValueError):
            validate_strategy_identity(row, mode="put")


@pytest.mark.parametrize("mode", ["put", "call"])
def test_summary_explains_only_winner_with_all_group_evidence(mode, monkeypatch):
    import pandas as pd
    from domain.domain import strategy_core
    from src.application.report_summaries import summarize_sell_call, summarize_sell_put

    rows = _rows(mode)
    winner = rank_candidates(rows, mode=mode)[0]["contract_symbol"]
    expected = explain_ranked_candidates(rows, mode=mode)[winner]
    calls = []
    explain = strategy_core._explain_rank

    def tracked(row, **kwargs):
        calls.append(row["contract_symbol"])
        return explain(row, **kwargs)

    monkeypatch.setattr(strategy_core, "_explain_rank", tracked)
    summarize = summarize_sell_put if mode == "put" else summarize_sell_call
    assert summarize(pd.DataFrame(rows), "NVDA")["ranking"] == expected
    assert calls == [winner]


# These expectations are frozen outputs, not a second implementation of the rule.
# Exercise the public group evaluator directly so facade identity validation cannot
# hide its validation order, optional scope fields, or Decimal boundary behavior.
def _expected_delivery(mode, *, reason, baseline=None, threshold=None, currency="USD",
                       detail=None, applied=False, step=.02, candidates=None):
    return {
        "mode": mode,
        "min_step_pct": step,
        "baseline_net_price": baseline,
        "threshold_net_price": threshold,
        "currency": currency,
        "applied": applied,
        "reason": reason,
        "reason_detail": detail,
        "candidates": candidates if candidates is not None else {
            "A": {"candidate_net_price": 98.0 if mode == "put" else 112.2,
                  "qualifies": None, "priority": False},
            "B": {"candidate_net_price": 97.0 if mode == "put" else 114.4,
                  "qualifies": None, "priority": False},
            "C": {"candidate_net_price": 99.0 if mode == "put" else 112.0,
                  "qualifies": None, "priority": False},
        },
    }


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("complete", [True, False], ids=["complete", "diagnostic"])
@pytest.mark.parametrize("context,reason,currency,detail", [
    pytest.param(None, "positions_unavailable", None, None, id="absent"),
    pytest.param("old-cache", "positions_unavailable", None, None, id="non-mapping"),
    pytest.param([], "positions_unavailable", None, None, id="non-mapping-empty"),
    pytest.param({"status": "unavailable", "reason": "actual_opening_fee_unavailable"},
                 "positions_unavailable", "USD", "actual_opening_fee_unavailable", id="unavailable"),
    pytest.param({"status": "not_applicable", "reason": "no_account"},
                 "not_applicable", "USD", "no_account", id="not-applicable"),
    pytest.param({"status": "unknown", "reason": "unrecognized"},
                 "positions_unavailable", "USD", "unrecognized", id="unknown-status"),
    pytest.param({"status": None}, "positions_unavailable", "USD", None, id="missing-status"),
    pytest.param({"prices": None}, "positions_unavailable", "USD", None, id="missing-prices"),
    pytest.param({"prices": ()}, "positions_unavailable", "USD", None, id="tuple-is-not-list"),
    pytest.param({"prices": {}}, "positions_unavailable", "USD", None, id="mapping-is-not-list"),
    pytest.param({"prices": []}, "no_positions", "USD", None, id="empty-positions"),
    pytest.param({"prices": [{"net_price": 100}, {}]},
                 "position_net_price_missing", "USD", None, id="partial-position-price"),
    pytest.param({"prices": [None]}, "position_net_price_missing", "USD", None, id="invalid-lot"),
])
def test_net_delivery_context_states_full_result(mode, complete, context, reason, currency, detail):
    rows = _rows(mode)
    if isinstance(context, dict):
        context = {**rows[0]["same_symbol_ranking_context"], **context}
    for row in rows:
        row["same_symbol_ranking_context"] = deepcopy(context)
    before = deepcopy(rows)
    expected = _expected_delivery(mode, reason=reason, currency=currency, detail=detail)
    if not complete:
        expected.update(applied=None, reason="group_not_provided")
        for item in expected["candidates"].values():
            item["priority"] = None
    assert evaluate_net_delivery_group(rows, mode=mode, complete=complete) == expected
    assert rows == before


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("policy", ["empty", "legacy", "old-version", "other-template", "mixed-legacy", "none"])
def test_net_delivery_inapplicable_policy_full_result(mode, complete, policy):
    rows = deepcopy(_rows(mode))
    if policy == "empty":
        rows = []
    elif policy == "legacy":
        for row in rows:
            row.pop("strategy_core")
    elif policy == "mixed-legacy":
        rows[1].pop("strategy_core")
    else:
        for row in rows:
            identity = row["strategy_core"]
            if policy == "old-version":
                identity["template_version"] = "0.2.0"
            elif policy == "other-template":
                identity["template"] = "wheel"
            else:
                identity["effective_parameters"]["min_net_delivery_step_pct"] = None
    # An inactive policy ignores scope conflicts, but still parses candidate prices.
    for row in rows:
        row["same_symbol_ranking_context"]["account"] = "other"
    expected = _expected_delivery(mode, reason="not_applicable", currency=None, step=None,
                                  candidates={} if policy == "empty" else None)
    if not complete:
        expected.update(applied=None, reason="group_not_provided")
        for item in expected["candidates"].values():
            item["priority"] = None
    before = deepcopy(rows)
    assert evaluate_net_delivery_group(rows, mode=mode, complete=complete) == expected
    assert rows == before


@pytest.mark.parametrize("mode,positions,baseline,threshold,prices", [
    pytest.param("put", [110, 100, 105], 100.0, 98.0, [98, 97, 99], id="put-minimum"),
    pytest.param("call", [100, 110, 105], 110.0, 112.2, [112.2, 114.4, 112], id="call-maximum"),
])
@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("state", ["new-tier", "no-tier", "missing-price", "all-missing"])
def test_net_delivery_qualification_and_reason_precedence(mode, positions, baseline, threshold, prices, complete, state):
    rows = _rows(mode, prices=positions)
    field = "breakeven" if mode == "put" else "net_sale_price"
    qualifications = [True, True, False]
    reason, applied = "new_tier", True
    if state == "no-tier":
        prices, qualifications = [baseline] * 3, [False] * 3
        reason, applied = "no_new_tier", False
    elif state == "missing-price":
        prices, qualifications = [prices[0], prices[1], None], [True, True, None]
        reason, applied = "candidate_net_price_missing", False
    elif state == "all-missing":
        prices, qualifications = [None] * 3, [None] * 3
        reason, applied = "candidate_net_price_missing", False
    for row, price in zip(rows, prices):
        row[field] = price
    rows[0]["same_symbol_ranking_context"]["reason"] = "frozen-position-detail"
    expected = _expected_delivery(
        mode, reason=reason if complete else "group_not_provided", baseline=baseline, threshold=threshold,
        detail="frozen-position-detail", applied=applied if complete else None,
        candidates={key: {"candidate_net_price": float(price) if price is not None else None,
                          "qualifies": qualifies, "priority": (applied and qualifies) if complete else None}
                    for key, price, qualifies in zip("ABC", prices, qualifications)},
    )
    # Missing candidates suppress actual priority, without erasing known qualifications.
    if complete and not applied:
        for item in expected["candidates"].values():
            item["priority"] = False
    before = deepcopy(rows)
    assert evaluate_net_delivery_group(rows, mode=mode, complete=complete) == expected
    assert rows == before


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("source", ["position", "candidate"])
@pytest.mark.parametrize("price", [None, True, False, 0, -1, "", " ", "bad", "NaN", "Infinity", "-Infinity", "1e100"])
def test_net_delivery_invalid_prices_have_distinct_full_results(mode, source, price):
    rows = _rows(mode)[:1]
    if source == "position":
        rows[0]["same_symbol_ranking_context"]["prices"] = [{"net_price": price}]
        expected = _expected_delivery(mode, reason="position_net_price_missing", candidates={
            "A": {"candidate_net_price": 98.0 if mode == "put" else 112.2,
                  "qualifies": None, "priority": False},
        })
    else:
        rows[0]["breakeven" if mode == "put" else "net_sale_price"] = price
        expected = _expected_delivery(
            mode, reason="candidate_net_price_missing", baseline=100.0 if mode == "put" else 110.0,
            threshold=98.0 if mode == "put" else 112.2,
            candidates={"A": {"candidate_net_price": None, "qualifies": None, "priority": False}},
        )
    assert evaluate_net_delivery_group(rows, mode=mode) == expected


@pytest.mark.parametrize("mode,position,price,baseline,threshold,net_price,qualifies", [
    pytest.param("put", "100.00000149", "98.000001", 100.000001, 98.00000098, 98.000001, False,
                 id="put-threshold-not-quantized"),
    pytest.param("call", "100.00000149", "102.000001", 100.000001, 102.00000102, 102.000001, False,
                 id="call-threshold-not-quantized"),
    pytest.param("put", Decimal("100"), Decimal("98.0000005"), 100.0, 98.0, 98.0, True,
                 id="put-candidate-half-even"),
    pytest.param("call", Decimal("100"), Decimal("101.9999995"), 100.0, 102.0, 102.0, True,
                 id="call-candidate-half-even"),
    pytest.param("put", "100.0000005", 98, 100.0, 98.0, 98.0, True, id="put-position-half-even"),
    pytest.param("call", "100.0000005", 102, 100.0, 102.0, 102.0, True, id="call-position-half-even"),
    pytest.param("put", "10000000000000000", "9800000000000000.000001",
                 1e16, 9.8e15, 9.8e15, False, id="put-comparison-before-float"),
    pytest.param("call", "10000000000000000", "10199999999999999.999999",
                 1e16, 1.02e16, 1.02e16, False, id="call-comparison-before-float"),
    pytest.param("put", "0.0000004", "0.0000004", 0.0, 0.0, 0.0, True, id="put-positive-rounds-to-zero"),
    pytest.param("call", "0.0000004", "0.0000004", 0.0, 0.0, 0.0, True, id="call-positive-rounds-to-zero"),
    pytest.param("put", " 1e2 ", "9.8e1", 100.0, 98.0, 98.0, True, id="put-numeric-strings"),
    pytest.param("call", " 1e2 ", "1.02e2", 100.0, 102.0, 102.0, True, id="call-numeric-strings"),
])
def test_net_delivery_decimal_boundaries_full_result(mode, position, price, baseline, threshold, net_price, qualifies):
    rows = _rows(mode, prices=[position])[:1]
    rows[0]["breakeven" if mode == "put" else "net_sale_price"] = price
    expected = _expected_delivery(
        mode, reason="new_tier" if qualifies else "no_new_tier", baseline=baseline, threshold=threshold,
        applied=qualifies, candidates={"A": {
            "candidate_net_price": net_price, "qualifies": qualifies, "priority": qualifies,
        }},
    )
    actual = evaluate_net_delivery_group(rows, mode=mode)
    assert actual == expected
    assert type(actual["baseline_net_price"]) is float
    assert type(actual["threshold_net_price"]) is float
    assert type(actual["candidates"]["A"]["candidate_net_price"]) is float


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("first_error", ["policy", "context", "symbols", "symbol", "mode", "account", "market", "currency"])
def test_net_delivery_validation_exception_order(mode, complete, first_error):
    rows = deepcopy(_rows(mode))
    rows[1]["strategy_core"] = deepcopy(rows[1]["strategy_core"])
    rows[1]["strategy_core"]["effective_parameters"]["min_net_delivery_step_pct"] = .03
    context = rows[0]["same_symbol_ranking_context"]
    context.update(symbol="OTHER", mode="other", account="other", market="other", currency="other")
    rows[1]["same_symbol_ranking_context"] = {**context, "prices": []}
    rows[1]["symbol"] = "MSFT"
    stages = ["policy", "context", "symbols", "symbol", "mode", "account", "market", "currency"]
    for stage in stages[:stages.index(first_error)]:
        if stage == "policy":
            rows[1]["strategy_core"]["effective_parameters"]["min_net_delivery_step_pct"] = .02
        elif stage == "context":
            rows[1]["same_symbol_ranking_context"] = deepcopy(context)
        elif stage == "symbols":
            rows[1]["symbol"] = "NVDA"
        else:
            expected_value = {"symbol": "NVDA", "mode": mode, "account": "lx", "market": "us"}[stage]
            for row in rows:
                row["same_symbol_ranking_context"][stage] = expected_value
    message = {
        "policy": "mixed same-symbol net delivery policy",
        "context": "mixed same-symbol position context",
        "symbols": "mixed symbols in net delivery group",
    }.get(first_error, f"net delivery context {first_error} conflicts with candidate")
    before = deepcopy(rows)
    with pytest.raises(ValueError) as error:
        evaluate_net_delivery_group(rows, mode=mode, complete=complete)
    assert type(error.value) is ValueError
    assert str(error.value) == message
    assert rows == before


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("status", ["available", "unavailable", "not_applicable"])
@pytest.mark.parametrize("key", ["symbol", "mode", "account", "market", "currency"])
def test_net_delivery_scope_checks_each_row_before_context_status(mode, status, key):
    rows = deepcopy(_rows(mode))
    rows[0]["same_symbol_ranking_context"]["status"] = status
    # Keep group consistency intact; account/market differ only on the second row.
    if key in ("account", "market"):
        rows[1]["strategy_core"] = deepcopy(rows[1]["strategy_core"])
        rows[1]["strategy_core"]["scope"][key] = "other"
    else:
        rows[0]["same_symbol_ranking_context"][key] = "other"
    with pytest.raises(ValueError) as error:
        evaluate_net_delivery_group(rows, mode=mode)
    assert str(error.value) == f"net delivery context {key} conflicts with candidate"


@pytest.mark.parametrize("mode", ["put", "call"])
def test_net_delivery_none_scope_is_optional_and_context_detail_is_preserved(mode):
    rows = deepcopy(_rows(mode))[:1]
    row = rows[0]
    row.update(symbol=None, currency=None)
    row["strategy_core"]["scope"].update(account=None, market=None)
    row["same_symbol_ranking_context"].update(symbol="OTHER", account="other", market="other", currency="HKD")
    expected = _expected_delivery(
        mode, reason="new_tier", baseline=100.0 if mode == "put" else 110.0,
        threshold=98.0 if mode == "put" else 112.2, currency="HKD", applied=True,
        candidates={"A": {"candidate_net_price": 98.0 if mode == "put" else 112.2,
                          "qualifies": True, "priority": True}},
    )
    assert evaluate_net_delivery_group(rows, mode=mode) == expected


@pytest.mark.parametrize("field", ["effective_parameters", "min_net_delivery_step_pct"])
def test_net_delivery_missing_policy_field_precedes_context_validation(field):
    rows = _rows("put")
    identity = rows[0]["strategy_core"]
    (identity if field == "effective_parameters" else identity["effective_parameters"]).pop(field)
    rows[1]["same_symbol_ranking_context"] = None
    with pytest.raises(KeyError) as error:
        evaluate_net_delivery_group(rows, mode="put", complete=False)
    assert type(error.value) is KeyError
    assert error.value.args == (field,)


@pytest.mark.parametrize("mode,price,threshold", [("put", 96.5, 96.5), ("call", 103.5, 103.5)])
def test_net_delivery_uses_supplied_step_and_contract_id_fallbacks(mode, price, threshold):
    rows = _rows(mode, prices=[100])
    for row in rows:
        row["strategy_core"]["effective_parameters"]["min_net_delivery_step_pct"] = .035
        row["breakeven" if mode == "put" else "net_sale_price"] = price
    rows[0].update(contract_symbol="", option_symbol="alias")
    rows[1].update(contract_symbol=0, option_symbol=123)
    rows[2].pop("contract_symbol")
    expected = _expected_delivery(
        mode, reason="new_tier", step=.035, baseline=100.0, threshold=threshold, applied=True,
        candidates={key: {"candidate_net_price": price, "qualifies": True, "priority": True}
                    for key in ("alias", "123", "")},
    )
    actual = evaluate_net_delivery_group(rows, mode=mode)
    assert actual == expected
    assert list(actual["candidates"]) == ["alias", "123", ""]


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("missing", [False, True])
def test_net_delivery_duplicate_id_overwrites_qualification_but_not_missing_price_evidence(mode, missing):
    # Higher-level facades reject duplicate IDs. The group evaluator's existing
    # dictionary and completeness semantics still belong to its frozen contract.
    rows = _rows(mode)[:2]
    rows[1]["contract_symbol"] = "A"
    field = "breakeven" if mode == "put" else "net_sale_price"
    rows[0][field] = None if missing else (98 if mode == "put" else 112.2)
    rows[1][field] = 100 if mode == "put" else 110
    expected = _expected_delivery(
        mode, reason="candidate_net_price_missing" if missing else "no_new_tier",
        baseline=100.0 if mode == "put" else 110.0, threshold=98.0 if mode == "put" else 112.2,
        candidates={"A": {"candidate_net_price": 100.0 if mode == "put" else 110.0,
                          "qualifies": False, "priority": False}},
    )
    assert evaluate_net_delivery_group(rows, mode=mode) == expected


@pytest.mark.parametrize("mismatch,message", [
    ("context", "mixed same-symbol position context"),
    ("symbol", "mixed symbols in net delivery group"),
])
def test_net_delivery_inactive_policy_still_checks_group_consistency(mismatch, message):
    rows = _rows("put")
    for row in rows:
        row.pop("strategy_core")
    if mismatch == "context":
        rows[1]["same_symbol_ranking_context"] = None
        rows[1]["symbol"] = "MSFT"
    else:
        rows[1]["symbol"] = "MSFT"
    with pytest.raises(ValueError) as error:
        evaluate_net_delivery_group(rows, mode="put", complete=False)
    assert str(error.value) == message


def test_net_delivery_invalid_scope_type_fails_after_group_consistency():
    rows = _rows("put")
    rows[0]["strategy_core"]["scope"] = None
    rows[1]["same_symbol_ranking_context"] = None
    with pytest.raises(ValueError, match="^mixed same-symbol position context$"):
        evaluate_net_delivery_group(rows, mode="put")
    rows[1]["same_symbol_ranking_context"] = rows[0]["same_symbol_ranking_context"]
    with pytest.raises(AttributeError) as error:
        evaluate_net_delivery_group(rows, mode="put")
    assert type(error.value) is AttributeError
    assert str(error.value) == "'NoneType' object has no attribute 'get'"


@pytest.mark.parametrize("mode", ["put", "call"])
def test_net_delivery_scope_validation_is_row_major(mode):
    rows = deepcopy(_rows(mode))
    rows[0]["currency"] = "HKD"
    rows[1]["strategy_core"] = deepcopy(rows[1]["strategy_core"])
    rows[1]["strategy_core"]["scope"]["account"] = "other"
    # The first row's last scope field wins over the next row's earlier field.
    with pytest.raises(ValueError) as error:
        evaluate_net_delivery_group(rows, mode=mode)
    assert str(error.value) == "net delivery context currency conflicts with candidate"
