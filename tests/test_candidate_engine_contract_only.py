from __future__ import annotations

import json

import pytest

from domain.domain.engine import (
    calculate_opening_candidate_metrics,
    evaluate_opening_candidate_policy,
    rank_candidate_rows,
)
from test_candidate_engine_contract import _policy_row
from test_candidate_engine_phase2_contract import _earnings_evidence, _opening_row


def _query(row: dict, *, mode: str = "put", **kwargs) -> dict:
    return evaluate_opening_candidate_policy(
        row,
        mode=mode,
        check_capacity=False,
        require_earnings_evidence=False,
        reject_known_earnings=False,
        **kwargs,
    )


def _conditions(decision: dict) -> dict:
    return {item["name"]: item for item in decision["conditions"]}


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("capacity", [None, 0, 1])
def test_capacity_is_opt_out_and_does_not_change_other_gates(mode, capacity):
    row = _policy_row(
        mode=mode,
        max_new_contracts=capacity,
        covered_contracts_available=capacity,
        spread_ratio=0.41,
    )
    legacy = evaluate_opening_candidate_policy(row, mode=mode)
    assert legacy == evaluate_opening_candidate_policy(row, mode=mode, check_capacity=True)
    assert "conditions" not in legacy
    assert (f"hard_capacity_{mode}" in {r["reason"] for r in legacy["rejects"]}) == (capacity != 1)
    query = _query(row, mode=mode)
    conditions = query.pop("conditions")
    legacy["rejects"] = [r for r in legacy["rejects"] if not r["reason"].startswith("hard_capacity_")]
    assert query == legacy  # Spread still fails; every other decision field is unchanged.
    assert {item["name"] for item in conditions}.isdisjoint({"capacity", "earnings", "concentration"})


@pytest.mark.parametrize("mode", ["put", "call"])
def test_accepted_query_exposes_effective_numeric_gates_without_account_evidence(mode):
    row = _policy_row(mode=mode)
    row.pop("max_new_contracts")
    row.pop("covered_contracts_available")
    row["earnings_evidence_status"] = "unavailable"
    decision = _query(row, mode=mode, min_dte=7, max_dte=60)
    assert decision["accepted"] is True
    conditions = _conditions(decision)
    assert len(conditions) == 8
    assert all(item["status"] == "pass" and item["reason_code"] is None for item in conditions.values())
    expected = {
        "dte": (43, "between", [7, 60]),
        "strike": (row["strike"], "between", [88, 110] if mode == "put" else [110, 132]),
        "annualized_net_return": (0.12, "gte", 0.10),
        "net_premium_cny": (700, "gte", 50),
        "spread_ratio": (0.08, "lte", 0.40),
        "iv_rv_ratio": (1.50, "gte", 1.10),
        "iv_minus_rv": (0.12, "gte", 0.05),
        "abs_delta": (0.30, "lte", 0.35),
    }
    for name, (actual, operator, value) in expected.items():
        assert conditions[name]["actual"] == actual
        assert conditions[name]["required"] == {"operator": operator, "value": value}
    json.dumps(decision, allow_nan=False)


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize(
    "field,name,threshold,failing,reason",
    [
        ("dte", "dte", 7, 6, "hard_dte"),
        ("annualized", "annualized_net_return", 0.10, 0.0999, "return_annualized"),
        ("net_income_cny", "net_premium_cny", 50, 49.99, "return_net_premium_cny"),
        ("spread_ratio", "spread_ratio", 0.40, 0.4001, "risk_spread"),
        ("iv_rv_ratio", "iv_rv_ratio", 1.10, 1.0999, "risk_iv_rv_ratio"),
        ("iv_minus_rv", "iv_minus_rv", 0.05, 0.0499, "risk_iv_minus_rv"),
    ],
)
def test_conditions_follow_inclusive_gates_and_distinguish_missing(mode, field, name, threshold, failing, reason):
    if field == "annualized":
        field = "annualized_net_return_on_cash_basis" if mode == "put" else "annualized_net_premium_return"
    for value, status in [(threshold, "pass"), (failing, "fail"), (None, "unknown"), (float("nan"), "unknown")]:
        decision = _query(_policy_row(mode=mode, **{field: value}), mode=mode, min_dte=7, max_dte=60)
        condition = _conditions(decision)[name]
        assert condition["status"] == status
        assert decision["accepted"] is (status == "pass")
        if status == "pass":
            assert condition["reason_code"] is None
        elif status == "unknown" and name == "net_premium_cny":
            assert condition["reason_code"] == "net_premium_cny_unavailable"
            assert decision["rejects"][0]["reason"] == "input_missing"
        else:
            assert condition["reason_code"] == reason
            assert reason in {r["reason"] for r in decision["rejects"]}
        assert condition["actual"] == (None if status == "unknown" else value)
        json.dumps(decision["conditions"], allow_nan=False)


@pytest.mark.parametrize(
    "mode,strike,bounds,reason_code",
    [
        ("put", 120, [120, 110], "put_strike_above_max"),
        ("call", 100, [110, 100], "call_strike_below_min"),
    ],
)
def test_exact_strike_outside_spot_rules_remains_rejected_with_actual_bounds(
    mode, strike, bounds, reason_code
):
    decision = _query(_policy_row(mode=mode, strike=strike), mode=mode, min_strike=strike, max_strike=strike)
    assert decision["accepted"] is False
    assert _conditions(decision)["strike"] == {
        "name": "strike", "status": "fail", "actual": strike,
        "required": {"operator": "between", "value": bounds}, "reason_code": reason_code,
    }


def test_conditions_resolve_row_policy_explicit_overrides_and_one_sided_bounds():
    row = _policy_row(
        mode="call", policy_min_dte=8, policy_max_dte=50,
        policy_min_annualized_return=0.11, policy_max_spread_ratio=0.2,
    )
    decision = _query(row, mode="call", min_dte=14, min_annualized_return=0.12, apply_default_call_strike_cap=False)
    conditions = _conditions(decision)
    assert decision["accepted"] is True
    assert conditions["dte"]["required"] == {"operator": "between", "value": [14, 50]}
    assert conditions["annualized_net_return"]["required"] == {"operator": "gte", "value": 0.12}
    assert conditions["spread_ratio"]["required"] == {"operator": "lte", "value": 0.2}
    assert conditions["strike"]["required"] == {"operator": "gte", "value": 110}
    one_sided = _conditions(_query(_policy_row(), max_dte=60))
    assert one_sided["dte"]["required"] == {"operator": "lte", "value": 60}
    assert "dte" not in _conditions(_query(_policy_row()))


def test_capacity_switch_does_not_disable_earnings_gates():
    row = _policy_row(earnings_evidence_status="unavailable")
    decision = evaluate_opening_candidate_policy(row, mode="put", check_capacity=False)
    assert decision["accepted"] is False
    assert decision["rejects"][0]["reason"] == "risk_earnings_unavailable"
    assert all(item["status"] == "pass" for item in decision["conditions"])


@pytest.mark.parametrize("mode,cap", [("put", 0.35), ("call", 0.35)])
@pytest.mark.parametrize("offset,status", [(0, "pass"), (0.0001, "fail"), (None, "unknown")])
def test_contract_only_retains_delta_qualification(mode, cap, offset, status):
    value = None if offset is None else cap + offset
    delta = None if value is None else (-value if mode == "put" else value)
    row = _policy_row(mode=mode, delta=delta, max_new_contracts=0, covered_contracts_available=0)
    decision = _query(row, mode=mode)
    condition = _conditions(decision)["abs_delta"]
    assert decision["accepted"] is (status == "pass")
    assert condition["status"] == status
    assert condition["actual"] == value
    assert condition["required"] == {"operator": "lte", "value": cap}
    if status != "pass":
        assert condition["reason_code"] == ("risk_delta_unavailable" if value is None else "risk_delta")
        assert [item["reason"] for item in decision["rejects"]] == [condition["reason_code"]]
    disabled = _query(row, mode=mode, max_abs_delta=None)
    assert disabled["accepted"] is True
    assert "abs_delta" not in _conditions(disabled)


def test_contract_only_delta_source_and_explicit_limit_override_row_policy():
    row = _policy_row(delta=-0.3, policy_max_abs_delta=None, delta_source="unverified")
    assert _query(row)["accepted"] is True
    decision = _query(row, max_abs_delta=0.4)
    assert decision["accepted"] is False
    assert _conditions(decision)["abs_delta"]["status"] == "unknown"
    row["delta_source"] = "opend_market_snapshot.option_delta"
    assert _query(row, max_abs_delta=0.2)["rejects"][0]["reason"] == "risk_delta"


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("currency,multiplier", [("USD", 100), ("HKD", 500)])
def test_query_uses_existing_obligation_metrics_returns_and_ranking(mode, currency, multiplier):
    row = _opening_row(
        mode=mode, currency=currency, strike=100 if mode == "put" else 120,
        bid=3, ask=3.10, multiplier=multiplier, chain_multiplier=multiplier,
        snapshot_multiplier=multiplier, max_new_contracts=0, covered_contracts_available=0,
    )
    metrics = calculate_opening_candidate_metrics(row, mode=mode, cny_per_currency_unit=7.2 if currency == "USD" else 0.9)
    assert "obligation" not in metrics
    net_premium = metrics["net_income"]
    if mode == "put":
        assert metrics["breakeven"] == pytest.approx(row["strike"] - net_premium / multiplier)
        denominator = row["strike"] * multiplier - net_premium
    else:
        assert metrics["strike_above_spot_pct"] == pytest.approx((row["strike"] - row["spot"]) / row["spot"])
        denominator = row["spot"] * multiplier
    assert metrics["period_net_return"] == pytest.approx(net_premium / denominator)
    candidate = {**row, **metrics}
    decision = _query(candidate, mode=mode, min_dte=7, max_dte=60)
    assert decision["accepted"] is True
    lower = {**candidate, "contract_symbol": "LOWER", "period_net_return_on_cash_basis": 0.0001, "period_net_premium_return": 0.0001}
    assert rank_candidate_rows([lower, candidate], mode=mode)[0] == candidate


@pytest.mark.parametrize(
    "mode,strike,cap_reason,strike_reason",
    [
        ("put", 50, "hard_capacity_put", "put_strike_below_min"),
        ("call", 150, "hard_capacity_call", "call_strike_above_max"),
    ],
)
def test_multi_reject_order_and_earnings_switch_matrix_remain_consistent(
    mode, strike, cap_reason, strike_reason
):
    bad_row = _policy_row(
        mode=mode,
        dte=3,
        strike=strike,
        max_new_contracts=0,
        covered_contracts_available=0,
        annualized_net_return_on_cash_basis=0.01,
        annualized_net_premium_return=0.01,
        net_income_cny=10,
        spread_ratio=0.9,
        iv_rv_ratio=0.5,
        iv_minus_rv=-0.1,
        delta=-0.6 if mode == "put" else 0.6,
        earnings_evidence_status="unavailable",
    )
    full = evaluate_opening_candidate_policy(bad_row, mode=mode, min_dte=7, max_dte=2)
    assert [item["reason"] for item in full["rejects"]] == [
        "hard_dte",
        "hard_dte",
        strike_reason,
        cap_reason,
        "return_annualized",
        "return_net_premium_cny",
        "risk_spread",
        "risk_iv_rv_ratio",
        "risk_iv_minus_rv",
        "risk_earnings_unavailable",
        "risk_delta",
    ]
    query = evaluate_opening_candidate_policy(bad_row, mode=mode, min_dte=7, max_dte=2, check_capacity=False)
    assert [item["reason"] for item in query["rejects"]] == [
        item["reason"] for item in full["rejects"] if item["reason"] != cap_reason
    ]
    assert [item["name"] for item in query["conditions"]] == [
        "dte",
        "strike",
        "annualized_net_return",
        "net_premium_cny",
        "spread_ratio",
        "iv_rv_ratio",
        "iv_minus_rv",
        "abs_delta",
    ]
    assert all(item["status"] == "fail" for item in query["conditions"])

    blocking_row = _policy_row(mode=mode, **_earnings_evidence(event_date="2026-09-12"))
    for req, rej, expected_accepted in [
        (True, True, False),
        (True, False, True),
        (False, True, True),
        (False, False, True),
    ]:
        decision = evaluate_opening_candidate_policy(
            blocking_row,
            mode=mode,
            require_earnings_evidence=req,
            reject_known_earnings=rej,
            check_capacity=False,
        )
        assert decision["accepted"] is expected_accepted
        if not expected_accepted:
            assert [item["reason"] for item in decision["rejects"]] == ["risk_earnings_event"]

    unavailable_ignored = evaluate_opening_candidate_policy(
        _policy_row(mode=mode, earnings_evidence_status="unavailable"),
        mode=mode,
        require_earnings_evidence=False,
        reject_known_earnings=True,
        check_capacity=False,
    )
    assert unavailable_ignored["accepted"] is True
