"""Stock-only risk, stock recovery and CSP recovery use distinct formulas."""
from decimal import Decimal
import json

from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
from domain.domain.performance.models import StockInstrumentKey
from src.application.performance.service import build_option_period_performance
from src.application.ledger.read_only_evidence import open_performance_query_repo
from test_evaluation_hand_calculation import hand_fixture
from test_performance_service_v2 import _ms


def test_empty_population_is_not_applicable():
    from src.application.performance.evaluation_holding_path import recovery_summary
    for summary in recovery_summary({}).values():
        assert summary["evaluable_batches"] == 0 and summary["missing_batches"] == 0
        assert all(summary[k]["status"] == "not_applicable" for k in (
            "average_recovered_days", "longest_trapped_days", "unrecovered_still_held", "sold_at_loss"))
    from src.application.performance.evaluation_holding_path import holding_paths
    from domain.domain.performance.evaluation_window import EvaluationWindow
    paths, summary = holding_paths({"performance_valuation_marks": []}, {}, stocks=[{
        "stock_lot_id": "long-call-exercise", "assigned_at_ms": 1000, "closed_at_ms": None,
        "cycle_closed": False, "strategy": "unattributed", "account": "lx", "broker": "富途", "currency": "USD"}],
        branches=[], period=EvaluationWindow("statement", 500, 2000))
    assert paths["long-call-exercise"]["first_csp_breakeven_days"]["status"] == "not_applicable"
    assert summary["csp"]["missing_batches"] == 0
    assert summary["csp"]["longest_trapped_days"]["status"] == "not_applicable"


def test_partial_sale_keeps_price_recovery_distinct_from_csp_net_recovery(tmp_path):
    from test_evaluation_hand_calculation import _option
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from domain.domain.performance.period import PeriodRequest, normalize_performance_period
    writer = SQLiteOptionPositionsRepository(tmp_path / "partial.sqlite3")
    writer.upsert_trade_event(_option("put", "open", "2026-09-01T10:00:00", price="2"))
    writer.upsert_trade_event(_option("assigned", "assignment", "2026-09-10T10:00:00", target="put", settlement={
        "side": "buy", "shares": 100, "price": "95", "currency": "CNY", "fees": "0",
        "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}}))
    stock_id = assigned_stock_lot_id_for_event("assigned")
    writer.upsert_assigned_stock_event({"stock_event_id": "partial-sale", "event_type": "sale", "account": "lx", "broker": "富途",
        "symbol": "SYNTH", "side": "sell", "currency": "CNY", "shares": 50, "price": "85", "fees": "0", "target_stock_lot_id": stock_id,
        "trade_time_ms": _ms("2026-09-11T09:00:00"), "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}})
    period = normalize_performance_period(PeriodRequest(period="month", month="2026-09"))
    start, end = _ms("2026-09-10T10:00:00"), period.effective_end_exclusive_at_ms
    cutoffs = list(range(start, end, 86400000)) + [end]
    scope = {"account": "lx", "broker": "futu", "currency": "CNY", "evidence_refs": ["synthetic"]}
    facts = {"schema_version": "performance_evaluation_evidence.v1", "settlement_confirmations": [
        {**scope, "kind": "holding_path_coverage", "stock_lot_id": stock_id, "start_at_ms": start, "end_at_ms": end,
         "cutoffs_ms": cutoffs, "calendar_timezone": "Asia/Shanghai", "calendar_complete_verified": True,
         "calendar_evidence_refs": ["synthetic"], "observation_resolution": "daily_cutoff"}],
        "corporate_actions_and_income": [{**scope, "kind": "coverage", "all_stock_lots": True, "status": "completeness_proven",
            "covered_kinds": ["dividend"], "start_at_ms": start - 1, "end_exclusive_at_ms": end + 1}],
        "supplemental_valuation_marks": [{**scope, "fact_id": f"mark-{i}", "instrument_key": StockInstrumentKey("SYNTH", "CNY").instrument_key,
            "price_basis": "broker_book", "effective_at_ms": at, "balance_boundary": "both", "price": "90" if i == 0 else "85" if i == 1 else "95"}
            for i, at in enumerate(cutoffs)]}
    evidence = tmp_path / "partial.json"
    def report():
        evidence.write_text(json.dumps(facts))
        return build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
            configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
    result = report()
    path = result["analysis"]["trade_quality"]["details"]["holding_paths"][stock_id]
    assert path["first_stock_breakeven_days"]["value"] == 2
    assert path["first_stock_breakeven_days"]["label"] == "股价回到接股成本"
    assert Decimal(path["final_stock_pnl"]["value"]) == -500
    assert Decimal(path["final_csp_pnl"]["value"]) == -300
    assert path["first_csp_breakeven_days"]["status"] == "unrecovered"
    for row in facts["supplemental_valuation_marks"][3:]:
        row["price"] = "101"
    recovered = report()["analysis"]["trade_quality"]["details"]["holding_paths"][stock_id]
    assert recovered["first_csp_breakeven_days"]["value"] == 3
    assert Decimal(recovered["final_csp_pnl"]["value"]) == 0
    # No stock-price recovery may be inferred from a later disposal receipt or
    # a quote after the batch has been cleared.
    cleared_at = _ms("2026-09-13T09:00:00")
    writer.upsert_assigned_stock_event({"stock_event_id": "final-sale", "event_type": "sale", "account": "lx", "broker": "富途",
        "symbol": "SYNTH", "side": "sell", "currency": "CNY", "shares": 50, "price": "95", "fees": "0", "target_stock_lot_id": stock_id,
        "trade_time_ms": cleared_at, "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}})
    facts["settlement_confirmations"][0].update(end_at_ms=cleared_at, cutoffs_ms=[*cutoffs[:3], cleared_at])
    facts["supplemental_valuation_marks"] = [{**r, "price": "90"} for r in facts["supplemental_valuation_marks"] if r["effective_at_ms"] < cleared_at]
    cleared = report()["analysis"]["trade_quality"]["details"]["holding_paths"][stock_id]
    assert cleared["first_stock_breakeven_days"]["value"] is None
    assert cleared["first_stock_breakeven_days"]["status"] == "unrecovered"
    assert Decimal(cleared["final_csp_pnl"]["value"]) == -300


def test_no_wheel_holding_path_stock_loss_but_csp_recovery_excludes_cc(tmp_path):
    writer, period, evidence = hand_fixture(tmp_path)
    facts = json.loads(evidence.read_text())
    scope = {"account": "lx", "broker": "futu", "currency": "CNY", "evidence_refs": ["synthetic"]}
    start, end = _ms("2026-09-10T10:00:00"), period.effective_end_exclusive_at_ms
    cutoffs = list(range(start, end, 86400000)) + [end]
    stock_id = assigned_stock_lot_id_for_event("assigned")
    facts["settlement_confirmations"] = [{**scope, "kind": "holding_path_coverage", "stock_lot_id": stock_id,
        "start_at_ms": start, "end_at_ms": end, "cutoffs_ms": cutoffs, "calendar_timezone": "Asia/Shanghai",
        "calendar_complete_verified": True, "calendar_evidence_refs": ["synthetic-all-days-observed"], "observation_resolution": "daily_cutoff"}]
    for i, at in enumerate(cutoffs):
        facts["supplemental_valuation_marks"].append({**scope, "fact_id": f"history-{i}", "price_basis": "broker_book",
            "instrument_key": StockInstrumentKey("SYNTH", "CNY").instrument_key, "effective_at_ms": at,
            "balance_boundary": "after_events", "price": "90" if i == 0 else "85.5" if i == 1 else "94"})
    evidence.write_text(json.dumps(facts))
    def report():
        return build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
            configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
    result = report()
    path = result["analysis"]["trade_quality"]["details"]["holding_paths"][stock_id]
    assert Decimal(path["holding_worst_floating_loss_rate"]["value"]) == Decimal("-0.1")
    assert Decimal(path["holding_worst_floating_loss"]["value"]) == -950
    assert path["first_stock_breakeven_days"]["status"] == "unrecovered"
    assert path["first_stock_breakeven_days"]["value"] is None
    assert path["first_csp_breakeven_days"]["value"] == 2
    assert Decimal(path["final_csp_pnl"]["value"]) == 97  # CC57 stays independent
    risk = result["analysis"]["trade_quality"]["details"]["assigned_stock_risk"][0]
    assert Decimal(risk["floating_loss_at_assignment"]["value"]) == -500
    summary = result["analysis"]["trade_quality"]["details"]["recovery_summary"]
    assert summary["stock"]["average_recovered_days"]["status"] == "not_applicable"
    assert summary["stock"]["unrecovered_still_held"]["numerator"] == 1
    assert summary["csp"]["average_recovered_days"]["value"] == "2"
    assert result["accounting"]["equity"]["accounts"][0]["net_pnl"]["value"] == "274"
    facts["supplemental_valuation_marks"] = [r for r in facts["supplemental_valuation_marks"] if r["fact_id"] != "history-1"]
    evidence.write_text(json.dumps(facts))
    missing = report()
    assert missing["analysis"]["trade_quality"]["details"]["holding_paths"][stock_id]["holding_worst_floating_loss"]["value"] is None
    assert missing["accounting"]["equity"]["accounts"][0]["net_pnl"]["value"] == "274"
