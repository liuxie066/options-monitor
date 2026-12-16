from copy import deepcopy
from decimal import Decimal
import json
import sqlite3

import pytest

from domain.domain.performance.evaluation import account_evaluation, occupied_capital
from domain.domain.performance.period import PeriodRequest, normalize_performance_period
from src.application.ledger.read_only_evidence import open_performance_query_repo
from src.application.performance.evaluation_evidence import load_evaluation_evidence
from src.application.performance.query_contracts import PerformanceQueryError
from src.application.performance.service import build_option_period_performance


def account_facts(start=1000, end=2592001000):
    scope = {"account": "lx", "broker": "futu", "currency": "CNY", "evidence_refs": ["synthetic"]}
    return {"physical_account_bindings": [scope],
            "account_equity_observations": [
                {**scope, "at_ms": start, "net_equity": "13000", "net_equity_verified": True,
                 "balance_boundary": "before_events"},
                {**scope, "at_ms": end, "net_equity": "15274", "net_equity_verified": True,
                 "balance_boundary": "before_events"}],
            "external_cash_flows": [{**scope, "fact_id": "deposit", "at_ms": start + 100,
                                     "amount": "2000", "boundary_verified": True,
                                     "equity_before": "13130", "equity_after": "15130"}],
            "cash_flow_completeness_proofs": [{**scope, "start_at_ms": start, "end_exclusive_at_ms": end,
                                              "status": "completeness_proven", "external_security_transfers": "none"}]}


def calculate(facts):
    return account_evaluation(facts, account="lx", broker="futu", currency="CNY", start=1000, end=2592001000)


def test_account_hand_calculation_and_missing_cut_is_local():
    facts = account_facts()
    result = calculate(facts)
    assert result["net_pnl"]["value"] == "274"
    assert Decimal(result["twr"]["value"]) == pytest.approx(Decimal("0.019612690019828159428034369"))
    assert Decimal(result["annualized_twr"]["value"]) == pytest.approx(Decimal("0.2666"), abs=Decimal("0.0001"))
    del facts["external_cash_flows"][0]["equity_before"]
    result = calculate(facts)
    assert result["net_pnl"]["value"] == "274"
    assert result["twr"]["value"] is None


def test_unproved_zero_and_security_transfers_are_not_profit():
    facts = account_facts()
    facts["external_cash_flows"] = []
    facts["cash_flow_completeness_proofs"] = []
    assert calculate(facts)["net_pnl"]["status"] == "paused_missing_evidence"
    facts = account_facts()
    facts["cash_flow_completeness_proofs"][0]["external_security_transfers"] = "present"
    assert calculate(facts)["net_pnl"]["status"] == "out_of_scope"


def test_duplicate_flows_count_once_and_conflicts_pause():
    facts = account_facts()
    facts["external_cash_flows"].append(deepcopy(facts["external_cash_flows"][0]))
    assert calculate(facts)["net_pnl"]["value"] == "274"
    facts["external_cash_flows"][-1]["amount"] = "2001"
    assert calculate(facts)["net_pnl"]["value"] is None


def test_exact_two_capital_denominators():
    day = 86400000
    result = occupied_capital([
        {"start_at_ms": 0, "end_exclusive_at_ms": 10 * day, "assets": {"stock": "100000"}},
        {"start_at_ms": 10 * day, "end_exclusive_at_ms": 30 * day, "assets": {}},
    ], start=0, end=30 * day, pnl="1000")
    assert Decimal(result["full_period_return"]["value"]) == Decimal("0.03")
    assert Decimal(result["holding_period_return"]["value"]) == Decimal("0.01")


def test_evidence_cannot_override_canonical_ledger(tmp_path):
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "trade_events": []}))
    with pytest.raises(PerformanceQueryError):
        load_evaluation_evidence(path)
    path.write_text('{"schema_version":"performance_evaluation_evidence.v1", "external_cash_flows": [], "external_cash_flows": []}')
    with pytest.raises(PerformanceQueryError):
        load_evaluation_evidence(path)


def test_minimal_old_ledger_evaluation_has_no_write_and_explicit_gaps(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE trade_events(event_json TEXT, trade_time_ms INTEGER, event_id TEXT)")
    before = path.read_bytes()
    report = build_option_period_performance(open_performance_query_repo(path),
        period=normalize_performance_period(PeriodRequest(period="month", month="2026-09")),
        config_key="us", configured_accounts=["lx"], basis="evaluation")
    assert report["accounting"]["equity"]["coverage"]["value"] is None
    assert report["quality"]["source_status"]["wheel_events"] == "uncollected"
    assert path.read_bytes() == before


def test_cross_period_option_profit_is_not_terminal_income_or_cash(tmp_path):
    from dataclasses import replace
    from domain.domain.performance.models import OptionInstrumentKey
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from test_performance_service_v2 import _event

    period = normalize_performance_period(PeriodRequest(period="month", month="2026-09"))
    opened = replace(_event("open", "open", "2026-08-15T10:00:00"), price=Decimal("1"))
    opened = replace(opened, raw_payload={**opened.raw_payload, "strategy": "csp"})
    closed = replace(_event("close", "close", "2026-09-15T10:00:00", target_lot_id="lot-1"), price=Decimal("0.6"))
    path = tmp_path / "ledger.sqlite3"
    writer = SQLiteOptionPositionsRepository(path)
    writer.upsert_trade_event(opened)
    writer.upsert_trade_event(closed)
    key = OptionInstrumentKey.from_contract_key(opened.contract_key, currency="USD", multiplier=100)
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1",
        "supplemental_valuation_marks": [{"fact_id": "opening-book", "instrument_key": key.instrument_key,
            "account": "lx", "broker": opened.contract_key.broker, "price_basis": "broker_book",
            "effective_at_ms": period.effective_start_at_ms, "price": "0.8"}]}))
    result = build_option_period_performance(open_performance_query_repo(path), period=period,
        config_key="us", configured_accounts=["lx"], basis="evaluation", evidence_file=evidence)
    amount = result["accounting"]["contributions"]["option"]["by_currency"]["USD"]
    assert Decimal(amount["net_cashflow"]) == -60
    assert Decimal(amount["opening_signed_value"]) == -80
    assert Decimal(amount["value"]) == 20
    assert amount["status"] == "observed"
    lot = result["accounting"]["contributions"]["option_lots"][0]
    assert Decimal(lot["period_pnl"]["value"]) == 20
    assert Decimal(lot["cycle_option_pnl"]["value"]) == 40
    assert result["analysis"]["trade_quality"]["cycles"][0]["wins"] == 1
    # A correction is read from the same canonical log, never from the evidence file.
    writer.upsert_trade_event(_event("void", "void", "2026-09-16T10:00:00", target_event_id="close"))
    updated = build_option_period_performance(open_performance_query_repo(path), period=period,
        config_key="us", configured_accounts=["lx"], basis="evaluation", evidence_file=evidence)
    assert updated["quality"]["input_digest"] != result["quality"]["input_digest"]
    assert updated["accounting"]["contributions"]["option"]["by_currency"]["USD"]["value"] is None


def test_real_http_and_local_evaluation_paths_match(service):
    from src.application.performance import query
    from src.application.agent_tools.positions import normalize_broker
    from src.infrastructure.option_performance_client import query_option_performance
    from test_performance_query_service import TOKEN, QUERY, _request
    url, _writer, path, cfg = service
    payload = {**QUERY, "basis": "evaluation"}
    remote, _, _ = query_option_performance(payload, url=url, token=TOKEN)
    local, _, _ = query.option_performance_report_tool(payload,
        load_runtime_config=lambda **kw: (path.parent / "config.json", cfg),
        resolve_public_data_config_path=lambda *args: path.parent / "data.json",
        normalize_broker=normalize_broker,
        resolve_option_positions_repo=lambda **kw: (path, open_performance_query_repo(path)),
        build_option_period_performance=build_option_period_performance, repo_base=lambda: path.parent,
        mask_path=lambda p: "<test>")
    assert remote == local
    assert _request(url, {**payload, "evidence_file": "/forbidden"})[0] == 400
    with pytest.raises(PerformanceQueryError):
        query_option_performance({**payload, "evidence_file": "/forbidden"}, url=url, token=TOKEN)


from test_performance_query_service import service  # noqa: E402,F401


def test_increased_roll_pairs_only_original_quantity_and_conserves_fees():
    from dataclasses import replace
    from domain.domain.performance.evaluation_rolls import evaluate_roll_steps
    from test_performance_service_v2 import _event
    close = _event("close", "close", "2026-09-01T10:00:00", target_lot_id="old")
    opened = _event("open", "open", "2026-09-01T10:01:00")
    def with_fee(event, price, contracts, fee):
        return replace(event, price=Decimal(price), contracts=contracts, fees=Decimal(fee),
                       raw_payload={**event.raw_payload,
                                    "fee_provenance": {"basis": "actual", "amount": fee, "source": "test"}})
    close = with_fee(close, "8", 1, "3")
    opened = with_fee(opened, "5", 2, "6")
    link = {"fact_id": "roll1", "close_event_id": "close", "open_event_id": "open", "evidence_refs": ["test"]}
    row = evaluate_roll_steps([close, opened], [link])[0]
    assert Decimal(row["paired_net_cash"]["value"]) == -306
    assert Decimal(row["additional_open_net_cash"]["value"]) == 497
    assert Decimal(row["total_net_cash"]["value"]) == 191
    assert row["additional_status"] == "paused_missing_evidence"
    assert Decimal(row["allocated_open_fee"]) + Decimal(row["additional_open_fee"]) == 6
    assert evaluate_roll_steps([close], [link])[0]["paired_net_cash"]["value"] is None


def test_carry_in_assigned_stock_uses_period_change_excluding_cc(tmp_path):
    from dataclasses import replace
    from domain.domain.performance.models import StockInstrumentKey
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from test_performance_assignment import _trade, _assign_put, _ms
    period = normalize_performance_period(PeriodRequest(period="month", month="2026-09"))
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    writer.upsert_trade_event(_trade(event_time_ms=_ms("2026-08-01T10:00:00"),
                                    raw_payload={"side": "sell", "fee_provenance": {"basis": "actual", "source": "test"}}))
    writer.upsert_trade_event(_assign_put(event_time_ms=_ms("2026-08-15T10:00:00")))
    # Both endpoint prices are verified book values, not current quotes or stock cost.
    key = StockInstrumentKey("NVDA", "USD")
    marks = [{"fact_id": str(at), "instrument_key": key.instrument_key, "account": "lx", "broker": "futu",
              "price_basis": "broker_book", "effective_at_ms": at, "price": price}
             for at, price in [(period.effective_start_at_ms, "90"), (period.effective_end_exclusive_at_ms, "94")]]
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "supplemental_valuation_marks": marks}))
    result = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=path)
    row = result["accounting"]["contributions"]["assigned_stock"]["lots"][0]
    assert row["shares_remaining"] == 100
    assert Decimal(row["period_stock_pnl"]["value"]) == 400
    assert Decimal(row["cycle_stock_pnl"]["value"]) == -600
    assert row["cycle_closed"] is False
    path.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "supplemental_valuation_marks": marks[1:]}))
    result = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=path)
    row = result["accounting"]["contributions"]["assigned_stock"]["lots"][0]
    assert row["period_stock_pnl"]["value"] is None
    assert Decimal(row["cycle_stock_pnl"]["value"]) == -600
    with sqlite3.connect(writer.db_path) as conn:
        conn.execute("DROP TABLE assigned_stock_events")
    result = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=path)
    assert result["accounting"]["contributions"]["assigned_stock"]["lots"][0]["cycle_stock_pnl"]["value"] is None


def test_multi_batch_coverage_keeps_unknown_source_and_adjusted_delivery():
    from domain.domain.performance.evaluation_coverage import coverage_snapshot, ambiguous_disposal_ranges
    lots = [{"stock_lot_id": "assigned", "shares": "200"}]
    calls = [{"open_event_id": "call", "contracts": 2, "delivery_shares_per_contract": "150"}]
    allocation = [{"open_event_id": "call", "stock_lot_id": "assigned", "shares": "200"},
                  {"open_event_id": "call", "stock_lot_id": "unattributed_inventory", "shares": "100"}]
    result = coverage_snapshot(total_shares=300, deliverable_shares=300, lots=lots, calls=calls, allocations=allocation)
    assert result["unattributed_shares"] == "100"
    assert result["locked_shares"]["value"] == "300"
    assert result["unlocked_deliverable_shares"]["value"] == "0"
    over = coverage_snapshot(total_shares=300, deliverable_shares=300, lots=lots,
        calls=[{**calls[0], "contracts": 3}], allocations=allocation)
    assert over["locked_shares"]["status"] == "paused_missing_evidence"
    ranges = ambiguous_disposal_ranges([*lots, {"stock_lot_id": "unknown", "shares": "100"}], 100)
    assert ranges["assigned"] == {"min_remaining": "100", "max_remaining": "200"}


def test_sharpe_uses_actual_daily_rf_and_does_not_skip_missing_day():
    from domain.domain.performance.evaluation_risk import evaluate_daily_risk
    rows = [{"twr": "0.0105" if n % 2 == 0 else "-0.0095", "evidence_refs": ["daily"],
             "risk_free_daily_return": "0", "rf_evidence_refs": ["rf"]} for n in range(60)]
    risk, sharpe = evaluate_daily_risk(rows, complete=True, start=0, end=90 * 86400000)
    assert Decimal(sharpe["value"]) == pytest.approx(Decimal("0.787"), abs=Decimal("0.001"))
    assert sharpe["status"] == "partial_warning"
    assert risk["daily_volatility"]["value"] is None  # Convention has not been authorized.
    rows[10]["twr"] = None
    risk, sharpe = evaluate_daily_risk(rows, complete=True, start=0, end=90 * 86400000)
    assert sharpe["value"] is None and risk["max_drawdown"]["value"] is None


@pytest.mark.parametrize("timestamp", [None, "not-time", True])
def test_invalid_flow_time_pauses_instead_of_disappearing(timestamp):
    facts = account_facts()
    facts["external_cash_flows"][0]["at_ms"] = timestamp
    assert calculate(facts)["net_pnl"]["status"] == "paused_missing_evidence"


def test_negative_twr_segments_and_short_window_annualization():
    facts = account_facts()
    facts["external_cash_flows"][0].update(equity_before="-100", equity_after="1900")
    assert calculate(facts)["twr"]["value"] is None
    facts = account_facts(start=1000, end=2000)
    facts["external_cash_flows"] = []
    result = account_evaluation(facts, account="lx", broker="futu", currency="CNY", start=1000, end=2000)
    assert result["twr"]["value"] is not None
    assert result["annualized_twr"]["missing_reasons"] == ["annualization_outside_numeric_range"]
    facts = account_facts()
    facts["account_equity_observations"].append({**facts["account_equity_observations"][0], "net_equity": "13000.00"})
    assert calculate(facts)["net_pnl"]["value"] == "274"


def test_supplement_cannot_supersede_canonical_mark_and_native_revision_is_global():
    from src.application.performance.evaluation_sources import strict_price, evaluation_marks
    native = {"fact_id": "db1", "instrument_key": "test", "effective_at_ms": 1000, "price": "0.80",
              "raw_json": '{"account":"LX", "broker":"futu", "price_basis":"broker_book"}'}
    select = lambda rows: strict_price(rows, instrument_key="test", at_ms=1000, account="lx", broker="富途")
    assert select([{**native, "_origin": "ledger"}])["value"] == "0.80"
    forged = {**native, "fact_id": "fake", "supersedes_fact_id": "db1", "price": "0.10"}
    marks = evaluation_marks({"performance_valuation_marks": [native]}, {"supplemental_valuation_marks": [forged]})
    assert select(marks)["value"] is None
    assert "supplemental_valuation_overrides_ledger" in select(marks)["missing_reasons"]
    revised = {**native, "fact_id": "db2", "supersedes_fact_id": "db1", "effective_at_ms": 1001}
    assert select([{**r, "_origin": "ledger"} for r in (native, revised)])["value"] is None
    assert select([{**native, "raw": []}])["missing_reasons"] == ["valuation_fact_conflict"]
    assert select([{**native, "price": None}])["missing_reasons"] == ["valuation_fact_conflict"]


@pytest.mark.parametrize("binding", [{"account": "lx"}, {"account": None, "broker": "futu", "currency": "CNY"}])
def test_bad_binding_is_input_error(tmp_path, binding):
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [binding]}))
    with pytest.raises(PerformanceQueryError):
        load_evaluation_evidence(path)


def test_invalid_capital_window_and_negative_asset_are_unavailable():
    assert occupied_capital([], start=0, end=0, pnl=0)["full_period_return"]["value"] is None
    value = occupied_capital([{"start_at_ms": 0, "end_exclusive_at_ms": 10,
                               "assets": {"good": "100", "bad": "-50"}}], start=0, end=10, pnl=1)
    assert value["full_period_return"]["missing_reasons"] == ["negative_asset_occupied_capital"]


def test_missing_trade_table_is_read_error_not_database_exception(tmp_path):
    from src.application.performance.service import OptionPerformanceReadError
    path = tmp_path / "empty.sqlite3"
    sqlite3.connect(path).close()
    with pytest.raises(OptionPerformanceReadError):
        build_option_period_performance(open_performance_query_repo(path),
            period=normalize_performance_period(PeriodRequest(period="month", month="2026-09")),
            config_key="us", configured_accounts=["lx"], basis="evaluation")


def test_bound_evidence_damage_is_service_read_error(service, tmp_path):
    from src.application.performance import query_http
    from test_performance_query_service import TOKEN, QUERY, _running, _request
    evidence = tmp_path / "bound.json"
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1"}))
    server = query_http.create_performance_query_server(config_key="us", config_path=tmp_path / "config.json",
                                                       token=TOKEN, evidence_file=evidence, port=0)
    with _running(server) as url:
        evidence.write_text("broken")
        status, body = _request(url, {**QUERY, "basis": "evaluation"})
        assert status == 503 and body["error"]["code"] == "READ_ERROR"
        evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1"}))
        status, body = _request(url, {**QUERY, "view": "breakdowns", "limit": 999})
        assert status == 400 and body["error"]["code"] == "INPUT_ERROR"


def test_risk_invalid_returns_preserve_gap_and_invalid_rf_is_local():
    from domain.domain.performance.evaluation_risk import evaluate_daily_risk
    rows = [{"twr": None, "evidence_refs": ["daily"]}]
    risk, ratio = evaluate_daily_risk(rows, complete=False, start=0, end=86400000)
    assert set(risk["max_drawdown"]["missing_reasons"]) == {"continuous_daily_twr_unproven", "daily_twr_missing"}
    rows = [{"twr": "-1.1", "evidence_refs": ["daily"]}]
    assert evaluate_daily_risk(rows, complete=True, start=0, end=86400000)[0]["max_drawdown"]["value"] is None
    rows = [{"twr": "0.01", "evidence_refs": ["daily"], "risk_free_daily_return": "bad",
             "rf_evidence_refs": ["rf"]} for _ in range(60)]
    risk, ratio = evaluate_daily_risk(rows, complete=True, start=0, end=370 * 86400000)
    assert risk["max_drawdown"]["value"] == "0"
    assert ratio["value"] is None
    facts = account_facts()
    facts["account_equity_observations"][0]["net_equity"] = "bad"
    assert calculate(facts)["net_pnl"]["missing_reasons"] == ["account_numeric_evidence_invalid"]


def test_coverage_reserved_lot_and_bad_ranges_are_rejected():
    from domain.domain.performance.evaluation_coverage import coverage_snapshot, ambiguous_disposal_ranges
    result = coverage_snapshot(total_shares=300, deliverable_shares=300,
        lots=[{"stock_lot_id": "unattributed_inventory", "shares": 100}], calls=[], allocations=[])
    assert result["locked_shares"]["value"] is None
    with pytest.raises(ValueError):
        ambiguous_disposal_ranges([{"stock_lot_id": "bad", "shares": -50}], 0)


def test_active_call_without_baseline_and_projection_conflict_are_explicit():
    from dataclasses import replace
    from domain.domain.ledger.projection import project_trade_events
    from src.application.performance.evaluation_inventory import coverage_reports
    from test_performance_service_v2 import _event
    event = _event("call", "open", "2026-09-01T10:00:00")
    event = replace(event, contract_key=replace(event.contract_key, option_type="call"))
    projection = project_trade_events([event])
    report = coverage_reports([], projection=projection, accounts=["lx"], broker=None, at_ms=2000, projection_conflict=False)
    assert report[0]["locked_shares"]["missing_reasons"] == ["stock_inventory_baseline_missing"]
    baseline = {"account": "lx", "broker": event.contract_key.broker, "symbol": "nvda", "at_ms": 2000,
                "total_shares": 100, "can_sell_qty": 100}
    report = coverage_reports([baseline], projection=projection, accounts=["lx"], broker=None, at_ms=2000, projection_conflict=True)
    assert report[0]["symbol"] == "NVDA"
    assert report[0]["locked_shares"]["missing_reasons"] == ["effective_trade_projection_conflict"]


def test_unfinished_assigned_cycle_is_not_a_win_even_when_profitable():
    from domain.domain.performance.evaluation import metric
    from domain.domain.performance.evaluation_quality import cycle_quality
    lot = {"lot_id": "put", "strategy": "csp", "currency": "USD", "option_type": "put",
           "position_side": "short",
           "assigned": True, "option_closed": True, "closed_at_ms": 2000, "cycle_option_pnl": metric(Decimal(197))}
    stock = {"source_option_lot_id": "put", "cycle_closed": False, "closed_at_ms": None,
             "cycle_stock_pnl": metric(Decimal(-100)), "cycle_income_pnl": metric(Decimal(0))}
    row = cycle_quality([lot], [stock], start=1000, end=5000)[0]
    assert row["sample_n"] == 0 and row["wins"] == 0 and row["open_n"] == 1
    stock.update(cycle_closed=True, closed_at_ms=4000)
    row = cycle_quality([lot], [stock], start=1000, end=5000)[0]
    assert row["sample_n"] == 1 and row["wins"] == 1
    assert row["expectancy"]["value"] == "97"


def test_wheel_partial_delivery_opens_parallel_round_and_paused_keeps_facts():
    from domain.domain.performance.evaluation_wheel import project_evaluation_wheel
    def action(identity, kind, opened, quantity, at, **extra):
        return {"fact_id": identity, "kind": kind, "open_event_id": opened, "branch_id": "B1",
                "quantity": str(quantity), "at_ms": at, "sequence": 0, "fraction": "1", **extra}
    events = [action("p1", "put_open", "p1", 2, 1),
              action("assigned", "put_assign", "p1", 2, 2, shares="200"),
              action("received", "stock_receive", "p1", 200, 3, stock_lot_id="S1"),
              action("cc1", "call_open", "cc1", 100, 4, source_round_open_event_id="p1"),
              action("cc-assigned", "call_assign", "cc1", 100, 5),
              action("delivered", "stock_deliver", "p1", 100, 6, stock_lot_id="S1"),
              action("p2", "put_open", "p2", 1, 7, branch_id="B2")]
    result = project_evaluation_wheel(events, control_history=[{"at_ms": 6, "state": "PAUSED"}], at_ms=10)
    assert result["coverage"]["status"] == "observed"
    assert len(result["rounds"]) == 2
    assert result["rounds"][0]["branches"]["B1"]["stock_shares"] == "100"
    assert result["rounds"][0]["closed"] is False
    assert result["rounds"][1]["branches"]["B2"]["put_contracts"] == "1"
    assert result["automatic_roll_allowed"] is False
    assert result["facts_processed"] == 7


def test_wheel_pure_put_continuations_no_empty_round_and_idempotence():
    from domain.domain.performance.evaluation_wheel import project_evaluation_wheel
    empty = project_evaluation_wheel([], control_history=[{"at_ms": 1, "state": "STOPPING"}], at_ms=10)
    assert empty["rounds"] == [] and empty["control_state"] == "STOPPED"
    rows = [{"fact_id": identity, "kind": kind, "open_event_id": opened, "branch_id": "B1",
             "quantity": "1", "at_ms": at, "sequence": 0, "fraction": "1"}
            for identity, kind, opened, at in [("p1", "put_open", "p1", 1), ("x1", "put_close", "p1", 2),
                                               ("p2", "put_open", "p2", 3), ("x2", "put_close", "p2", 4)]]
    result = project_evaluation_wheel(rows + [rows[0]], control_history=[{"at_ms": 5, "state": "STOPPING"}], at_ms=10)
    assert len(result["rounds"]) == 1 and result["facts_processed"] == 4
    assert result["rounds"][0]["exit_kind"] == "put_only_closed"
    assert result["rounds"][0]["closed"] is False


def test_long_put_exercise_and_missing_stock_close_time_quality():
    from domain.domain.performance.evaluation import metric
    from domain.domain.performance.evaluation_quality import cycle_quality
    lot = {"lot_id": "put", "strategy": "unassigned", "currency": "USD", "option_type": "put",
           "position_side": "long", "assigned": True, "option_closed": True, "closed_at_ms": 2000,
           "cycle_option_pnl": metric(Decimal(10))}
    assert cycle_quality([lot], [], start=1000, end=5000)[0]["sample_n"] == 1
    lot.update(position_side="short", strategy="csp")
    stock = {"source_option_lot_id": "put", "cycle_closed": True, "closed_at_ms": None,
             "cycle_stock_pnl": metric(Decimal(1))}
    result = cycle_quality([lot], [stock], start=1000, end=5000)[0]
    assert result["sample_n"] == 0 and result["pending_n"] == 1
    assert result["win_rate"]["status"] == "paused_missing_evidence"
    result = cycle_quality([lot], [], start=3000, end=5000)[0]
    assert result["pending_n"] == 0 and result["historical_unresolved_n"] == 1


def test_wheel_real_service_uses_canonical_assignment_even_when_fees_missing(tmp_path):
    from test_performance_assignment import _repo_with_assignment
    writer = _repo_with_assignment(tmp_path)
    evidence = tmp_path / "wheel.json"
    instance = {"wheel_instance_id": "W1", "account": "lx", "broker": "futu", "symbol": "NVDA", "currency": "USD",
                "control_history": [{"at_ms": 1, "state": "PAUSED"}],
                "option_bindings": [{"open_event_id": "open-put", "branch_id": "B1",
                                     "delivery_shares_per_contract": "100", "evidence_refs": ["synthetic-binding"]}]}
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "wheel_metadata": [instance]}))
    result = build_option_period_performance(open_performance_query_repo(writer.db_path),
        period=normalize_performance_period(PeriodRequest(period="month", month="2026-06")),
        config_key="us", configured_accounts=["lx"], basis="evaluation", evidence_file=evidence)
    wheel = result["perspectives"]["wheel"][0]
    assert wheel["coverage"]["status"] == "observed"
    assert wheel["rounds"][0]["branches"]["B1"]["stock_shares"] == "100"
    assert wheel["rounds"][0]["win_eligible"] is False
    assert wheel["rounds"][0]["cycle_pnl"]["value"] is None
    assert wheel["included_in_account_strategy_sum"] is False
    assert wheel["automatic_open_allowed"] is False
    from test_performance_assignment import _trade, _contract_key, _ms
    future = _trade(event_id="future-call", lot_id="future-call-lot", event_time_ms=_ms("2026-07-01T10:00:00"),
                    contract_key=_contract_key(option_type="call"))
    writer.upsert_trade_event(future)
    instance["option_bindings"].append({"open_event_id": "future-call", "branch_id": "future", "evidence_refs": ["future"]})
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "wheel_metadata": [instance]}))
    updated = build_option_period_performance(open_performance_query_repo(writer.db_path),
        period=normalize_performance_period(PeriodRequest(period="month", month="2026-06")),
        config_key="us", configured_accounts=["lx"], basis="evaluation", evidence_file=evidence)
    assert updated["perspectives"]["wheel"][0] == wheel
    instance["option_bindings"] = None
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "wheel_metadata": [instance]}))
    updated = build_option_period_performance(open_performance_query_repo(writer.db_path),
        period=normalize_performance_period(PeriodRequest(period="month", month="2026-06")),
        config_key="us", configured_accounts=["lx"], basis="evaluation", evidence_file=evidence)
    assert updated["perspectives"]["wheel"][0]["coverage"]["value"] is None


def test_dividend_receipt_does_not_count_income_twice():
    from domain.domain.performance.evaluation_income import stock_dividend_contribution
    scope = {"account": "lx", "broker": "futu", "currency": "USD", "stock_lot_id": "S1", "evidence_refs": ["test"]}
    rows = [{**scope, "kind": "coverage", "status": "completeness_proven", "covered_kinds": ["dividend"],
             "start_at_ms": 0, "end_exclusive_at_ms": 3000},
            {**scope, "kind": "dividend_entitlement", "at_ms": 1000, "entitlement_id": "D1", "net_amount": "15", "net_amount_verified": True},
            {**scope, "kind": "dividend_payment", "at_ms": 2000, "entitlement_id": "D1", "net_amount": "15", "net_amount_verified": True}]
    value = stock_dividend_contribution(rows, account="lx", broker="futu", currency="USD", stock_lot_id="S1", start=0, end=3000)
    assert value["value"] == "15"


def test_csp_delivery_cash_adds_frozen_once_and_does_not_pool_currencies():
    from domain.domain.ledger.projection import project_trade_events
    from src.application.performance.evaluation_capital import current_capital
    from test_performance_service_v2 import _event
    opened = _event("put", "open", "2026-09-01T10:00:00")
    scope = {"account": "lx", "broker": opened.contract_key.broker, "at_ms": 2000, "evidence_refs": ["test"],
             "cash_verified": True, "available_cash_excludes_frozen": True}
    facts = {"cross_broker_asset_snapshots": [{**scope, "currency": "USD", "available_cash": "5000", "csp_frozen_cash": "5000"},
                                            {**scope, "currency": "HKD", "available_cash": "1000000", "csp_frozen_cash": "0"}],
             "settlement_confirmations": [{"kind": "contract_terms", "source_trade_event_id": "put",
                                           "delivery_shares_per_contract": "150", "evidence_refs": ["adjusted-terms"]}]}
    rows = current_capital(facts, projection=project_trade_events([opened]), accounts=["lx"], broker=None,
                           at_ms=2000, projection_conflict=False)
    usd = next(row for row in rows if row["currency"] == "USD")
    assert usd["csp_delivery_demand"]["value"] == "15000"
    assert usd["cash_after_all_csp_delivery"]["value"] == "-5000"
    assert usd["cross_currency_cash_netting"] is False


def test_pending_wheel_delivery_stays_locked_and_stock_fractions_conserve():
    from domain.domain.performance.evaluation_wheel import project_evaluation_wheel
    def action(identity, kind, opened, quantity, at, **extra):
        return {"fact_id": identity, "kind": kind, "open_event_id": opened, "branch_id": "B1",
                "quantity": str(quantity), "at_ms": at, "sequence": 0, "fraction": "1", **extra}
    rows = [action("p1", "put_open", "p1", 2, 1), action("a1", "put_assign", "p1", 2, 2, shares="200"),
            action("s1", "stock_receive", "p1", 200, 3, stock_lot_id="S1"),
            action("c1", "call_open", "c1", 100, 4, source_round_open_event_id="p1"),
            action("ca", "call_assign", "c1", 100, 5),
            action("c2", "call_open", "c2", 100, 6, source_round_open_event_id="p1"),
            action("c3", "call_open", "c3", 100, 7, source_round_open_event_id="p1")]
    result = project_evaluation_wheel(rows, at_ms=10)
    assert "wheel_call_coverage_exceeds_stock" in result["coverage"]["missing_reasons"]
    state = result["rounds"][0]["branches"]["B1"]
    assert state["call_shares"] == "100" and state["pending_deliver"] == "100"


def test_dividend_bad_coverage_and_orphan_receipt_are_not_zero():
    from domain.domain.performance.evaluation_income import stock_dividend_contribution
    scope = {"account": "lx", "broker": "futu", "currency": "USD", "stock_lot_id": "S1", "evidence_refs": ["test"]}
    proof = {**scope, "kind": "coverage", "status": "completeness_proven", "covered_kinds": ["dividend"],
             "start_at_ms": 0, "end_exclusive_at_ms": 3000}
    receipt = {**scope, "kind": "dividend_payment", "at_ms": 1000, "entitlement_id": "unknown", "net_amount": "15"}
    arguments = dict(account="lx", broker="futu", currency="USD", stock_lot_id="S1", start=0, end=3000)
    assert stock_dividend_contribution([proof, receipt], **arguments)["value"] is None
    assert stock_dividend_contribution([{**proof, "covered_kinds": None}], **arguments)["value"] is None
    assert stock_dividend_contribution([proof], **{**arguments, "end": None})["value"] is None


def test_zero_close_assignment_alias_is_consumed_once_and_replays_voids(tmp_path):
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from test_performance_assignment import _trade, _assign_put, _ms
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    writer.upsert_trade_event(_trade(event_time_ms=_ms("2026-04-01T10:00:00")))
    writer.upsert_trade_event(_trade(event_id="zero", event_type="close", event_time_ms=_ms("2026-05-01T09:00:00"),
        lot_id=None, target_lot_id="lot-put", price=0, raw_payload={"side": "buy", "fee_provenance": {"basis": "actual", "source": "test"}}))
    writer.upsert_trade_event(_assign_put(event_time_ms=_ms("2026-05-01T10:00:00")))
    evidence = tmp_path / "aliases.json"
    proof = {"kind": "terminal_alias", "zero_close_event_id": "zero", "assignment_event_id": "assign-put", "evidence_refs": ["settlement-confirmation"]}
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "settlement_confirmations": [proof, proof]}))
    arguments = dict(period=normalize_performance_period(PeriodRequest(period="month", month="2026-05")),
                     config_key="us", configured_accounts=["lx"], basis="evaluation", evidence_file=evidence)
    report = build_option_period_performance(open_performance_query_repo(writer.db_path), **arguments)
    assert report["quality"]["normalization"]["terminal_aliases"] == [{"zero_close_event_id": "zero", "assignment_event_id": "assign-put", "contracts": 1}]
    assert report["accounting"]["contributions"]["assigned_stock"]["lots"][0]["shares_remaining"] == 100
    earlier = build_option_period_performance(open_performance_query_repo(writer.db_path),
        **{**arguments, "period": normalize_performance_period(PeriodRequest(period="month", month="2026-04"))})
    assert "effective_trade_projection_conflict" not in earlier["accounting"]["contributions"]["option"]["diagnostics"]
    writer.upsert_trade_event(_trade(event_id="void-zero", event_type="void", contracts=0, price=0, lot_id=None,
        event_time_ms=_ms("2026-05-02T10:00:00"), target_event_id="zero", raw_payload={}))
    report = build_option_period_performance(open_performance_query_repo(writer.db_path), **arguments)
    assert report["quality"]["normalization"]["terminal_aliases"] == []
    assert report["accounting"]["contributions"]["assigned_stock"]["lots"][0]["shares_remaining"] == 100



@pytest.mark.parametrize("service", ["explicit_csp"], indirect=True)
def test_exact_dual_windows_keep_boundary_events_separate_on_real_paths(service):
    from src.application.performance import query
    from src.application.agent_tools.positions import normalize_broker
    from src.infrastructure.option_performance_client import query_option_performance
    from test_performance_query_service import TOKEN
    from test_performance_service_v2 import _ms
    url, _writer, path, cfg = service
    reports = {}
    for kind in ("observation", "statement"):
        payload = {"basis": "evaluation", "config_key": "us", "window_kind": kind,
                   "start_at_ms": _ms("2026-09-01T10:00:00"), "end_at_ms": _ms("2026-09-02T10:00:00")}
        remote, _, _ = query_option_performance(payload, url=url, token=TOKEN)
        local, _, _ = query.option_performance_report_tool(payload,
            load_runtime_config=lambda **kw: (path.parent / "config.json", cfg),
            resolve_public_data_config_path=lambda *args: path.parent / "data.json", normalize_broker=normalize_broker,
            resolve_option_positions_repo=lambda **kw: (path, open_performance_query_repo(path)),
            build_option_period_performance=build_option_period_performance, repo_base=lambda: path.parent,
            mask_path=lambda p: "<test>")
        assert remote == local
        reports[kind] = remote
    observed = reports["observation"]["accounting"]["contributions"]["option"]["by_currency"]["USD"]
    statement = reports["statement"]["accounting"]["contributions"]["option"]["by_currency"]["USD"]
    assert Decimal(observed["net_cashflow"]) == -300
    assert Decimal(statement["net_cashflow"]) == 600
    assert reports["observation"]["analysis"]["trade_quality"]["cycles"][0]["wins"] == 3
    assert reports["statement"]["analysis"]["trade_quality"]["cycles"][0]["open_n"] == 3
    assert reports["observation"]["quality"]["input_digest"] != reports["statement"]["quality"]["input_digest"]


def test_exact_account_window_uses_its_own_balance_semantics():
    scope = {"account": "lx", "broker": "futu", "currency": "CNY", "evidence_refs": ["test"]}
    facts = {"account_equity_observations": [{**scope, "at_ms": at, "net_equity": value,
             "balance_boundary": boundary, "net_equity_verified": True}
             for at, value, boundary in [(1000, "100", "before_events"), (2000, "100", "before_events"),
                                         (1000, "100", "after_events"), (2000, "200", "after_events")]],
             "cash_flow_completeness_proofs": [
                 {**scope, "start_at_ms": 1000, "end_exclusive_at_ms": 2000, "status": "completeness_proven", "external_security_transfers": "none"},
                 {**scope, "start_at_ms": 1000, "end_at_ms": 2000, "event_inclusion": "(start,end]", "status": "completeness_proven", "external_security_transfers": "none"}],
             "external_cash_flows": [{**scope, "fact_id": "deposit", "at_ms": 2000, "amount": "100", "boundary_verified": True,
                                      "equity_before": "100", "equity_after": "200"}]}
    before = account_evaluation(facts, account="lx", broker="futu", currency="CNY", start=1000, end=2000)
    after = account_evaluation(facts, account="lx", broker="futu", currency="CNY", start=1000, end=2000, balance_boundary="after_events")
    assert before["net_pnl"]["value"] == after["net_pnl"]["value"] == "0"
    assert before["net_pnl"]["external_net_flow"] == "0" and after["net_pnl"]["external_net_flow"] == "100"


def test_conflicting_alias_quantities_are_not_added_and_bad_ids_stay_local():
    from src.application.performance.evaluation_normalization import normalize_terminal_aliases
    from test_performance_assignment import _trade, _assign_put
    opened = _trade(contracts=3)
    zero = _trade(event_id="zero", event_type="close", contracts=3, price=0, lot_id=None, target_lot_id="lot-put",
                  event_time_ms=1500, raw_payload={"side": "buy"})
    assigned = _assign_put(contracts=3)
    snapshot = {"trade_events": [r.to_dict() for r in (opened, zero, assigned)]}
    proof = {"kind": "terminal_alias", "zero_close_event_id": "zero", "assignment_event_id": "assign-put", "evidence_refs": ["test"]}
    result, summary = normalize_terminal_aliases(snapshot,
        {"settlement_confirmations": [{**proof, "overlap_contracts": 1}, {**proof, "overlap_contracts": 2},
                                      {**proof, "zero_close_event_id": ["bad"]}]}, end_ms=3000)
    assert len(result["trade_events"]) == 3
    assert summary["terminal_aliases"] == []
    assert summary["conflicting_alias_pairs"] == [["zero", "assign-put"]]
    assert summary["rejected_proofs"] == 1


def test_dividend_proofs_do_not_cross_or_poison_windows():
    from domain.domain.performance.evaluation_income import stock_dividend_contribution
    scope = {"account": "lx", "broker": "futu", "currency": "USD", "stock_lot_id": "S1", "evidence_refs": ["test"]}
    proof = {**scope, "kind": "coverage", "status": "completeness_proven", "covered_kinds": ["dividend"],
             "start_at_ms": 0, "end_exclusive_at_ms": 3000}
    after_proof = {**proof, "event_inclusion": "(start,end]"}
    right = {**scope, "kind": "dividend_entitlement", "at_ms": 3000, "entitlement_id": "D1", "net_amount": "25", "net_amount_verified": True}
    arguments = dict(account="lx", broker="futu", currency="USD", stock_lot_id="S1", start=0, end=3000)
    assert stock_dividend_contribution([proof, after_proof, right], **arguments, balance_boundary="after_events")["value"] == "25"
    assert stock_dividend_contribution([proof, after_proof, right], **arguments)["value"] == "0"
    assert stock_dividend_contribution([after_proof, right], **arguments)["value"] is None


def test_capital_snapshots_are_selected_before_or_after_events():
    from domain.domain.ledger.projection import project_trade_events
    from src.application.performance.evaluation_capital import current_capital
    from test_performance_service_v2 import _event
    opened = _event("put", "open", "2026-09-01T10:00:00")
    scope = {"account": "lx", "broker": opened.contract_key.broker, "currency": "USD", "at_ms": 2000,
             "cash_verified": True, "available_cash_excludes_frozen": False, "evidence_refs": ["test"]}
    before = {**scope, "available_cash": "20000", "balance_boundary": "before_events"}
    after = {**scope, "available_cash": "21000", "balance_boundary": "after_events"}
    facts = {"cross_broker_asset_snapshots": [before, after], "settlement_confirmations": [
        {"kind": "contract_terms", "source_trade_event_id": "put", "delivery_shares_per_contract": "100", "evidence_refs": ["test"]}]}
    kwargs = dict(projection=project_trade_events([opened]), accounts=["lx"], broker=None, at_ms=2000, projection_conflict=False)
    assert current_capital(facts, **kwargs)[0]["cash_after_all_csp_delivery"]["value"] == "10000"
    assert current_capital(facts, **kwargs, balance_boundary="after_events")[0]["cash_after_all_csp_delivery"]["value"] == "11000"
    facts["cross_broker_asset_snapshots"] = [before]
    assert current_capital(facts, **kwargs, balance_boundary="after_events")[0]["cash_after_all_csp_delivery"]["value"] is None


def test_exact_query_rejects_calendar_parameters():
    from src.application.performance.query import normalize_option_performance_request
    from src.application.agent_tools.positions import normalize_broker
    with pytest.raises(PerformanceQueryError, match="Choose an exact window"):
        normalize_option_performance_request({"basis": "evaluation", "window_kind": "statement",
            "start_at_ms": 1000, "end_at_ms": 2000, "period": "month", "month": "2026-05"}, normalize_broker=normalize_broker)
def test_daily_recovery_and_extreme_losses_keep_open_drawdown_and_ties():
    from domain.domain.performance.evaluation_risk import evaluate_daily_risk
    day = 86400000
    rows = [{"twr": rate, "start_at_ms": i * day, "end_at_ms": (i + 1) * day,
             "evidence_refs": ["synthetic"], "net_pnl": {"value": amount, "missing_reasons": []}}
            for i, (rate, amount) in enumerate([("-0.1", "-100"), ("-0.1", "-90"), ("0.3", "243"), ("-0.2", "-210.6")])]
    risk, _ = evaluate_daily_risk(rows, complete=True, start=0, end=4 * day, calendar_timezone="UTC")
    recovery = risk["recovery"]
    assert recovery["longest_underwater_days"] == 3
    assert recovery["value"][0]["decline_days"] == 2 and recovery["value"][0]["recovery_days"] == 1
    assert recovery["value"][1]["recovered_at_ms"] is None
    assert recovery["value"][1]["recovery_days"] is None
    extremes = risk["daily_extremes"]
    assert extremes["max_loss_rate"]["value"] == "0.2"
    assert extremes["max_loss_amount"]["value"] == "210.6"
    assert extremes["longest_losing_days"]["value"] == 2
    assert extremes["longest_losing_days"]["periods"][0]["cumulative_net_pnl"]["value"] == "-190"
    assert evaluate_daily_risk(rows, complete=False, start=0, end=4 * day)[0]["recovery"]["value"] is None
    rows[1]["twr"] = "0"
    assert evaluate_daily_risk(rows, complete=True, start=0, end=4 * day, calendar_timezone="UTC")[0]["recovery"]["value"] is None
    for rates in (["0", "0.02"], ["0", "0.05", "-0.02", "0.05"]):
        clear = [{"twr": r, "evidence_refs": ["test"], "end_at_ms": (i + 1) * day} for i, r in enumerate(rates)]
        recovery = evaluate_daily_risk(clear, complete=True, start=0, end=len(rates) * day, calendar_timezone="UTC")[0]["recovery"]
        assert recovery["status"] == "observed"
