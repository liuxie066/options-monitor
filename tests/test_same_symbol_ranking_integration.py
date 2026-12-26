"""Frozen group -> ordering -> sealed explanation -> read-only user projections."""
from copy import deepcopy

import pandas as pd
import pytest

from domain.domain.strategy_core import (
    CallCapacityInputs,
    CurrencyConverter,
    ExchangeRates,
    InsuranceUnderwritingConfig,
    PutCapacityInputs,
    ShortVolPortfolioContext,
    calculate_capacity,
    calculate_constraints,
    calculate_metrics,
    evaluate_candidate_decision,
    evaluate_candidates,
    explain_ranked_candidates,
    resolve_strategy,
    validate_strategy_identity,
)
from src.application.candidate_scanning import attach_strategy_identity
from src.application.daily_decision_brief_service import _candidate_view
from src.application.daily_decision_brief_renderer import _candidate_metric_details
from src.application.opening_candidate_snapshot import ranked_opening_candidates, OpeningCandidateSnapshotError
from src.application.report_summaries import summarize_sell_put, summarize_sell_call
from test_opening_candidate_snapshot import _publish_opening_manifest, _scan_status, _seal_snapshot
from test_same_symbol_ranking import _rows
from test_scan_decision_clock import NOW, quote

RATES = ExchangeRates(0.14, 0.92)


def candidate(mode="put", symbol="NVDA", strike=90):
    row = quote(
        mode,
        symbol=symbol,
        stock_owner="US." + symbol,
        strike=strike,
        contract_symbol=f"US.{symbol}260918{mode[0].upper()}{strike}000",
        decision_now_utc=NOW.isoformat(),
        avg_cost=80,
        shares_total=300,
        shares_can_sell=200,
        shares_locked=100,
    )
    if mode == "call":
        row["spot"] = 85
    strategy = resolve_strategy(
        mode=mode, account="lx", market="us", config=InsuranceUnderwritingConfig(min_dte=7, max_dte=60)
    )
    row.pop("net_income_cny", None)
    row.pop("option_contract_point_value_cny", None)
    row.update(calculate_metrics(row, mode=mode, avg_cost=80, exchange_rates=RATES))
    inputs = PutCapacityInputs((("USD", 100000),), (), "fresh") if mode == "put" else CallCapacityInputs(300, 200, 100)
    capacity = calculate_capacity(
        row, mode=mode, capacity_inputs=inputs, exchange_rate_converter=CurrencyConverter(RATES)
    )
    row.update(capacity)
    if mode == "call":
        row["max_new_contracts"] = capacity["covered_contracts_available"]
    row = calculate_constraints(
        row,
        mode=mode,
        risk_ctx=ShortVolPortfolioContext(None, {}, {}, None),
        exchange_rate_converter=CurrencyConverter(RATES),
        strategy=strategy,
    )
    row = attach_strategy_identity(row, strategy)
    decision = evaluate_candidates([row], strategy=strategy)["decisions"][0]["opening_decision"]
    assert decision["accepted"], decision["rejects"]
    return decision["normalized_input"], decision


def seal(base, records, mode="put"):
    rows = [r for r, d in records if d["accepted"]]
    payload = _seal_snapshot(
        base,
        run_id="parity",
        account="lx",
        scan_statuses=[_scan_status(s, mode, "completed") for s in sorted({r["symbol"] for r, d in records})],
        final_candidates={mode: rows},
        candidate_evaluations={mode: [{"normalized_input": r, "opening_decision": d} for r, d in records]},
    )
    _publish_opening_manifest(base, payload)
    return payload


@pytest.mark.parametrize("summarize", [summarize_sell_put, summarize_sell_call])
def test_legacy_summary_does_not_require_contract_or_strategy_identity(summarize):
    summary = summarize(pd.DataFrame([{"symbol": "NVDA", "strike": 100, "currency": "USD"}]), "NVDA")
    assert summary["candidate_count"] == 1
    assert "ranking" not in summary


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("missing", [False, True])
def test_full_group_seal_summary_offline_and_brief_agree(tmp_path, mode, missing):
    records = []
    for strike, donor in zip((90, 95), (_rows(mode)[0], _rows(mode)[2])):
        row, _ = candidate(mode, strike=strike)
        # Accepted fixtures exercise a supplied net price, not a new quote owner.
        for field in ("breakeven", "net_sale_price", "same_symbol_ranking_context", "period_net_return"):
            if field in donor:
                row[field] = deepcopy(donor[field])
        row["period_net_return_on_cash_basis" if mode == "put" else "period_net_premium_return"] = donor["period_net_return"]
        if missing and strike == 95:
            row.pop("breakeven" if mode == "put" else "net_sale_price", None)
        decision = evaluate_candidate_decision(row, strategy=validate_strategy_identity(row, mode=mode))["opening_decision"]
        assert decision["accepted"]
        records.append((decision["normalized_input"], decision))
    before = deepcopy(records)
    payload = seal(tmp_path, records, mode)
    assert records == before
    ranked = ranked_opening_candidates(payload, mode=mode)
    target_id = records[0][0]["contract_symbol"]
    target = next(item for item in ranked if item["facts"]["contract_symbol"] == target_id)
    tier = target["ranking"]["net_delivery_tier"]
    assert tier == {
        "mode": mode, "min_step_pct": .02,
        "baseline_net_price": 100.0 if mode == "put" else 110.0,
        "threshold_net_price": 98.0 if mode == "put" else 112.2,
        "currency": "USD", "applied": not missing,
        "reason": "candidate_net_price_missing" if missing else "new_tier", "reason_detail": None,
        "candidate_net_price": 98.0 if mode == "put" else 112.2,
        "qualifies": True, "priority": not missing,
        "price_basis": "current_limit_estimate_opening_fees_only",
        "message": "本组候选净价不完整，沿用原排序" if missing else "新档位优先",
    }
    assert tier["qualifies"] is True
    assert tier["priority"] is (not missing)
    assert ranked[0]["facts"]["contract_symbol"] == records[1 if missing else 0][0]["contract_symbol"]
    summarize = summarize_sell_put if mode == "put" else summarize_sell_call
    summary = summarize(pd.DataFrame([r for r, _ in records]), "NVDA")
    assert summary["ranking"]["net_delivery_tier"] == ranked[0]["ranking"]["net_delivery_tier"]
    from src.application.agent_tools.candidate_rank_impl import candidate_rank_explain_tool
    page, _, _ = candidate_rank_explain_tool(
        {"account": "lx", "run_id": "parity", "mode": mode, "top_n": 1},
        repo_base=lambda: tmp_path, resolve_output_root=lambda _: tmp_path, mask_path=str,
    )
    assert page["returned_count"] == 1
    assert page["ranked_summary"][0]["net_delivery_tier"] == ranked[0]["ranking"]["net_delivery_tier"]
    recomputed = explain_ranked_candidates([r for r, _ in records], mode=mode)
    for item in ranked:
        assert recomputed[item["facts"]["contract_symbol"]] == item["ranking"]
    family = "sell_put" if mode == "put" else "covered_call"
    view = _candidate_view({**target["facts"], "ranking": target["ranking"]}, family=family, rank=2)
    assert view["metrics"]["net_delivery_tier"] == tier
    text = "\n".join(_candidate_metric_details(view, family=family, market="US"))
    for removed in (tier["message"], "净接货价", "净卖出价", "仅计开仓费用"):
        assert removed not in text
    # Explanation drift is detected independently of a still-correct ordering.
    target_record = next(r for r in payload["ranked_candidates"] if r["candidate_id"] == target["candidate_id"])
    target_record["ranking"]["net_delivery_tier"]["priority"] = missing
    assert target_record["ranking"] != recomputed[target["facts"]["contract_symbol"]]


def test_final_only_context_is_rejected_by_snapshot(tmp_path):
    row, decision = candidate()
    row = deepcopy(row)
    row["same_symbol_ranking_context"] = _rows("put")[0]["same_symbol_ranking_context"]
    from test_opening_candidate_snapshot import _seal_snapshot, _scan_status
    with pytest.raises(OpeningCandidateSnapshotError, match="context mismatch"):
        _seal_snapshot(tmp_path, run_id="mismatch", scan_statuses=[_scan_status("NVDA", "put", "completed")],
                       final_candidates={"put": [row]}, candidate_evaluations={"put": [
                           {"normalized_input": decision["normalized_input"], "opening_decision": decision}]})


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("state", ["available", "unavailable", "old_cache"])
def test_underwriting_freezes_price_context_in_decision_and_final_rows(mode, state):
    from src.application.sell_put_strategy_risk import enrich_and_filter_sell_put_underwriting
    from src.application.covered_call_strategy_risk import enrich_and_filter_covered_call_underwriting
    from test_strategy_core_integration import _portfolio, CONVERTER
    row, _ = candidate(mode)
    strategy = validate_strategy_identity(row, mode=mode)
    context = _portfolio()
    context["option_ctx"].update(
        filters={"account": "lx", "broker": "富途"}, decision_state_fingerprint="frozen-ledger",
        ordinary_opening_prices={"status": "available", "by_symbol": {"NVDA": {mode: {
            "status": state, "reason": None if state == "available" else "actual_opening_fee_unavailable",
            "currency": "USD", "prices": [{"lot_id": "existing", "net_price": 100}],
        }}}},
    )
    if state == "old_cache":
        context["option_ctx"].pop("ordinary_opening_prices")
    decisions = []
    kwargs = {"df_labeled": pd.DataFrame([row]), "symbol": "NVDA", "portfolio_ctx": context,
              "exchange_rate_converter": CONVERTER, "resolved_strategy": strategy,
              "decision_sink_fn": decisions.extend}
    if mode == "put":
        result = enrich_and_filter_sell_put_underwriting(**kwargs, sell_put_cfg={})
    else:
        result = enrich_and_filter_covered_call_underwriting(**kwargs, sell_call_cfg={})
    assert len(result) == 1 and len(decisions) == 1
    frozen = decisions[0]["normalized_input"]["same_symbol_ranking_context"]
    assert frozen == result.iloc[0]["same_symbol_ranking_context"]
    assert frozen["status"] == ("unavailable" if state == "old_cache" else state)
    assert frozen["decision_state_fingerprint"] == "frozen-ledger"
    assert context["option_ctx"]["decision_state_fingerprint"] == "frozen-ledger"


@pytest.mark.parametrize("mode", ["put", "call"])
@pytest.mark.parametrize("state,reason,message,qualifications,applied,has_threshold", [
    pytest.param("new-tier", "new_tier", None, [True, True, False], True, True, id="new-tier"),
    pytest.param("candidate-missing", "candidate_net_price_missing", "本组候选净价不完整，沿用原排序",
                 [True, True, None], False, True, id="candidate-missing"),
    pytest.param("no-tier", "no_new_tier", "没有合格新档位，沿用原排序",
                 [False, False, False], False, True, id="no-tier"),
    pytest.param("empty", "no_positions", "无对应普通开放仓位，沿用原排序",
                 [None, None, None], False, False, id="empty"),
    pytest.param("unavailable", "positions_unavailable", "无法判断档位：持仓成本证据不足，沿用原排序",
                 [None, None, None], False, False, id="unavailable"),
    pytest.param("position-missing", "position_net_price_missing", "无法判断档位：持仓净价不完整，沿用原排序",
                 [None, None, None], False, False, id="position-missing"),
    pytest.param("not-applicable", "not_applicable", "未提供账户持仓上下文，沿用原排序",
                 [None, None, None], False, False, id="not-applicable"),
    pytest.param("old-context", "positions_unavailable", "无法判断档位：持仓成本证据不足，沿用原排序",
                 [None, None, None], False, False, id="old-context"),
])
def test_net_delivery_public_consumers_preserve_full_tiers(mode, state, reason, message, qualifications,
                                                         applied, has_threshold):
    from domain.domain.strategy_core import explain_rank, rank_candidates

    rows = _rows(mode)
    context = rows[0]["same_symbol_ranking_context"]
    field = "breakeven" if mode == "put" else "net_sale_price"
    detail = None
    if state == "candidate-missing":
        rows[2].pop(field)
    elif state == "no-tier":
        for row in rows:
            row[field] = 100 if mode == "put" else 110
    elif state == "empty":
        context["prices"] = []
    elif state == "unavailable":
        detail = "actual_opening_fee_unavailable"
        context.update(status="unavailable", reason=detail)
    elif state == "position-missing":
        context["prices"].append({"net_price": None})
    elif state == "not-applicable":
        detail = "no_account"
        context.update(status="not_applicable", reason=detail)
    elif state == "old-context":
        for row in rows:
            row.pop("same_symbol_ranking_context")
    # Candidate absence cannot replace a position/context diagnostic when there
    # is no usable threshold. Test this through the consuming public facades too.
    if not has_threshold:
        rows[2].pop(field)
    before = deepcopy(rows)
    ranked = rank_candidates(rows, mode=mode)
    order = ["A", "B", "C"] if applied else ["C", "A", "B"]
    assert [row["contract_symbol"] for row in ranked] == order
    assert ranked == [before["ABC".index(key)] for key in order]
    explanations = explain_ranked_candidates(rows, mode=mode)
    for index, key in enumerate("ABC"):
        priority = applied and qualifications[index]
        price = (100.0 if mode == "put" else 110.0) if state == "no-tier" else (
            [98.0, 97.0, 99.0] if mode == "put" else [112.2, 114.4, 112.0]
        )[index]
        if index == 2 and (state == "candidate-missing" or not has_threshold):
            price = None
        expected = {
            "mode": mode, "min_step_pct": .02,
            "baseline_net_price": (100.0 if mode == "put" else 110.0) if has_threshold else None,
            "threshold_net_price": (98.0 if mode == "put" else 112.2) if has_threshold else None,
            "currency": None if state == "old-context" else "USD",
            "applied": applied, "reason": reason, "reason_detail": detail,
            "candidate_net_price": price, "qualifies": qualifications[index], "priority": priority,
            "price_basis": "current_limit_estimate_opening_fees_only",
            "message": message or ("新档位优先" if priority else "未达到新档位，排在优先组之后"),
        }
        assert explanations[key]["net_delivery_tier"] == expected
        assert explanations[key]["rank_reason"].startswith(expected["message"] + "；")
        diagnostic = explain_rank(rows[index], mode=mode)["net_delivery_tier"]
        assert diagnostic == {
            **expected, "applied": None, "reason": "group_not_provided", "priority": None,
            "message": "未提供完整候选组，无法判断是否采用优先规则",
        }
    # Selecting one explanation must still evaluate the complete group.
    assert explain_ranked_candidates(rows, mode=mode, only_contract="A") == {"A": explanations["A"]}
    summarize = summarize_sell_put if mode == "put" else summarize_sell_call
    assert summarize(pd.DataFrame(rows), "NVDA")["ranking"] == explanations[order[0]]
    assert rows == before
