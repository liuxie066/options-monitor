"""Unified portfolio occupation and concentration, without Wheel configuration."""
from decimal import Decimal
import json

from src.application.performance.service import build_option_period_performance
from src.application.ledger.read_only_evidence import open_performance_query_repo
from test_evaluation_hand_calculation import hand_fixture, _option


def test_capital_error_schema_and_two_broker_endpoint_without_cash():
    from src.application.performance.evaluation_capital_history import portfolio_utilization
    from domain.domain.performance.evaluation import occupied_capital
    from domain.domain.performance.evaluation_window import EvaluationWindow
    missing = occupied_capital([], start=1000, end=2000, pnl="10")
    assert missing["full_period_annualized_return"]["value"] is None
    assert missing["holding_period_annualized_return"]["value"] is None
    assert "short_term_annualization" in missing
    facts = {"physical_account_bindings": [], "cross_broker_asset_snapshots": []}
    for owner in ("富途", "other"):
        scope = {"account": "lx", "broker": owner, "currency": "CNY", "evidence_refs": ["synthetic"],
            "occupation_complete_verified": True, "net_equity_verified": True, "net_equity": "100000", "assets": [_asset("same-local-id", 30000)]}
        facts["physical_account_bindings"].append({k: scope[k] for k in ("account", "broker", "currency")})
        facts["cross_broker_asset_snapshots"].extend([
            {**scope, "kind": "capital_segment", "start_at_ms": 1000, "end_exclusive_at_ms": 2000,
             "interval_complete_verified": True, "available_cash_verified": True, "available_cash": "50000"},
            {**scope, "kind": "capital_endpoint", "at_ms": 2000}])
    rows = portfolio_utilization(facts, period=EvaluationWindow("statement", 1000, 2000), accounts=["lx"], broker=None, projection_conflict=False)
    assert Decimal(rows[0]["current_utilization"]["value"]) == Decimal("0.3")
    assert Decimal(rows[0]["full_period_average"]["value"]) == 60000


def _asset(identity, value, exposures=()):
    return {"asset_id": identity, "occupied_value": str(value), "strategy_exposures": [
        {"strategy": s, "value": str(v)} for s, v in exposures], "evidence_refs": ["synthetic"]}


def test_no_wheel_portfolio_capital_and_strategy_denominators(tmp_path):
    writer, period, evidence = hand_fixture(tmp_path)
    facts = json.loads(evidence.read_text())
    start, end = period.effective_start_at_ms, period.effective_end_exclusive_at_ms
    mid = (start + end) // 2
    scope = {"account": "lx", "broker": "futu", "currency": "CNY", "evidence_refs": ["synthetic"],
             "occupation_complete_verified": True, "net_equity_verified": True}
    assets = [_asset("assigned-500", 50000, [("csp", 50000), ("cc", 50000)]),
              _asset("unknown-1000", 100000, [("unattributed", 100000), ("cc", 50000)])]
    facts["cross_broker_asset_snapshots"] = [
        {**scope, "kind": "capital_segment", "start_at_ms": start, "end_exclusive_at_ms": mid,
         "interval_complete_verified": True, "assets": assets, "net_equity": "1000000", "available_cash": "102000", "available_cash_verified": True},
        {**scope, "kind": "capital_segment", "start_at_ms": mid, "end_exclusive_at_ms": end,
         "interval_complete_verified": True, "assets": assets, "net_equity": "500000", "available_cash": "50000", "available_cash_verified": True},
        {**scope, "kind": "capital_endpoint", "at_ms": end, "assets": assets, "net_equity": "500000"}]
    evidence.write_text(json.dumps(facts))
    report = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
    history = report["analysis"]["capital"]["capital_accounts"][0]
    assert Decimal(history["full_period_average"]["value"]) == 150000  # never 250000
    assert Decimal(history["average_utilization"]["value"]) == Decimal("0.225")
    assert Decimal(history["current_utilization"]["value"]) == Decimal("0.3")
    assert Decimal(history["minimum_available_cash"]["value"]) == 50000
    assert Decimal(report["analysis"]["capital"]["portfolio_utilization"][0]["current_utilization"]["value"]) == Decimal("0.3")
    # The pre-existing claims still reconcile as declared physical exposure.
    # No lot or completeness evidence backs them, so they cannot be published as strategy results.
    from domain.domain.performance.evaluation import occupied_capital
    from src.application.performance.evaluation_capital_history import occupation
    scopes = facts["cross_broker_asset_snapshots"][:2]
    sources = {r["strategy"]: r["period_pnl"] for r in report["accounting"]["contributions"]["strategies"]}
    rows = {name: occupied_capital([{"start_at_ms": r["start_at_ms"], "end_exclusive_at_ms": r["end_exclusive_at_ms"],
            "assets": occupation(r)[1][name]} for r in scopes], start=start, end=end, pnl=sources.get(name))
            for name in ("cc", "csp", "unattributed")}
    assert report["homepage"][0]["capital_efficiency"]["full_period_return"]["value"] is None
    assert Decimal(rows["csp"]["full_period_average"]["value"]) == 50000
    assert Decimal(rows["cc"]["full_period_average"]["value"]) == 100000
    assert rows["cc"]["full_period_annualized_return"]["value"] is not None
    assert rows["unattributed"]["full_period_return"]["value"] is None  # no invented source PnL
    assert report["accounting"]["equity"]["accounts"][0]["net_pnl"]["value"] == "274"
    assert report["perspectives"]["wheel_coverage"]["status"] == "not_applicable"
    facts["cross_broker_asset_snapshots"].append({**facts["cross_broker_asset_snapshots"][-1], "net_equity": "510000"})
    evidence.write_text(json.dumps(facts))
    conflicted = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
    history = conflicted["analysis"]["capital"]["capital_accounts"][0]
    assert history["current_utilization"]["value"] is None
    assert Decimal(history["average_utilization"]["value"]) == Decimal("0.225")
    assert conflicted["homepage"][0]["capital_efficiency"]["holding_period_return"]["value"] is None
    facts["cross_broker_asset_snapshots"].pop()
    facts["cross_broker_asset_snapshots"][0]["net_equity"] = "0"
    evidence.write_text(json.dumps(facts))
    report = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
    history = report["analysis"]["capital"]["capital_accounts"][0]
    assert history["average_utilization"]["status"] == "not_applicable"
    assert history["historical_peak"]["value"] == "150000"


def test_cross_broker_concentration_and_three_put_scenarios(tmp_path):
    writer, period, evidence = hand_fixture(tmp_path)
    for event in [_option("current-put", "open", "2026-09-28T10:00:00", price="1", contracts=4)]:
        writer.upsert_trade_event(event)
    facts = json.loads(evidence.read_text())
    at = period.effective_end_exclusive_at_ms
    scope = {"account": "lx", "currency": "CNY", "evidence_refs": ["synthetic"], "at_ms": at}
    facts["physical_account_bindings"].append({**scope, "broker": "other"})
    def stock(qty):
        return {"asset_id": "stock", "asset_type": "stock", "symbol": "SYNTH", "quantity": str(qty),
                "reporting_unit_price": "100", "currency": "CNY", "value": str(qty * 100), "evidence_refs": ["synthetic"]}
    def cash(value):
        return {"asset_id": "cash", "asset_type": "cash", "currency": "CNY", "value": str(value), "evidence_refs": ["synthetic"]}
    facts["cross_broker_asset_snapshots"] = [
        {**scope, "broker": "futu", "kind": "cross_broker_non_option_snapshot", "assets": [stock(1500), cash(140000)],
         "non_option_assets_complete_verified": True, "declared_brokers": ["futu", "other"]},
        {**scope, "broker": "other", "kind": "cross_broker_non_option_snapshot", "assets": [stock(1000), cash(610000)],
         "non_option_assets_complete_verified": True, "declared_brokers": ["futu", "other"]},
        {**scope, "broker": "futu", "available_cash": "102000", "csp_frozen_cash": "38000", "available_cash_excludes_frozen": True, "cash_verified": True},
        {**scope, "broker": "futu", "kind": "candidate_scenario", "symbol": "SYNTH", "option_type": "put",
         "strike": "95", "delivery_shares_per_contract": "100", "net_premium": "200", "candidate_verified": True}]
    facts["settlement_confirmations"] = [{"kind": "contract_terms", "source_trade_event_id": "current-put", "delivery_shares_per_contract": 100, "evidence_refs": ["terms"]}]
    evidence.write_text(json.dumps(facts))
    def report(broker=None):
        return build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
            configured_accounts=["lx"], config_key="us", broker=broker, basis="evaluation", evidence_file=evidence)
    concentration = report()["analysis"]["capital"]["portfolio_concentration"][0]
    position = next(r for r in concentration["positions"] if r["symbol"] == "SYNTH")
    assert concentration["coverage"]["value"] is not None, concentration
    assert Decimal(position["current"]["investment_concentration"]["value"]) == Decimal("0.25")
    put = next(r for r in position["scenarios"] if r["option_type"] == "put")
    assert abs(Decimal(put["existing_same_side_assigned"]["investment_concentration"]["value"]) - Decimal("0.289421")) < Decimal("0.000001")
    candidate = put["with_candidate_assigned"]
    assert Decimal(candidate["execution_cash_after_assignment"]["value"]) == 92700
    assert abs(Decimal(candidate["additional_csp_pressure"]["value"]) - Decimal("0.093137")) < Decimal("0.000001")
    assert abs(Decimal(candidate["investment_concentration"]["value"]) - Decimal("0.299192")) < Decimal("0.000001")
    assert report("futu")["analysis"]["capital"]["portfolio_concentration"][0]["coverage"]["value"] is None
    restricted = next(r for r in report("futu")["analysis"]["capital"]["portfolio_concentration"][0]["positions"] if r["symbol"] == "SYNTH")
    assert restricted["scenarios"][0]["with_candidate_assigned"]["additional_csp_pressure"]["value"] is None
    writer.upsert_trade_event(_option("other-put", "open", "2026-09-28T10:01:00", symbol="MSFT", strike="200"))
    cash_row = facts["cross_broker_asset_snapshots"][2]
    cash_row["csp_frozen_cash"] = "58000"
    facts["settlement_confirmations"].append({"kind": "contract_terms", "source_trade_event_id": "other-put", "delivery_shares_per_contract": 100, "evidence_refs": ["terms"]})
    evidence.write_text(json.dumps(facts))
    position = next(r for r in report()["analysis"]["capital"]["portfolio_concentration"][0]["positions"] if r["symbol"] == "SYNTH")
    assert position["scenarios"][0]["with_candidate_assigned"]["execution_cash_after_assignment"]["value"] is None
    cash_row.update(csp_frozen_by_symbol={"SYNTH": "38000", "MSFT": "20000"}, frozen_breakdown_verified=True)
    facts["cross_broker_asset_snapshots"].append({**facts["cross_broker_asset_snapshots"][3], "option_type": "call", "strike": "105", "net_premium": "300"})
    facts["cross_broker_asset_snapshots"].append({**facts["cross_broker_asset_snapshots"][3], "symbol": "NOHOLD", "balance_boundary": "after_events"})
    evidence.write_text(json.dumps(facts))
    positions = report()["analysis"]["capital"]["portfolio_concentration"][0]["positions"]
    position = next(r for r in positions if r["symbol"] == "SYNTH")
    assert Decimal(position["scenarios"][0]["with_candidate_assigned"]["execution_cash_after_assignment"]["value"]) == 92700
    assert Decimal(position["scenarios"][1]["with_candidate_assigned"]["execution_cash_after_assignment"]["value"]) == 112800
    assert "NOHOLD" not in {r["symbol"] for r in positions}
    from dataclasses import replace
    from domain.domain.ledger import ContractKey
    extra = _option("unbound", "open", "2026-09-28T10:02:00")
    extra = replace(extra, contract_key=ContractKey.from_values(**{**extra.contract_key.to_dict(), "broker": "ibkr"}))
    writer.upsert_trade_event(extra)
    unbound = report()["analysis"]["capital"]["portfolio_concentration"][0]
    assert extra.contract_key.broker in unbound["missing_brokers"]
    assert unbound["coverage"]["value"] is None
