"""Design hand calculations through canonical SQLite and the original query service."""
from decimal import Decimal
import json

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
from domain.domain.performance.models import OptionInstrumentKey, StockInstrumentKey
from domain.domain.performance.period import PeriodRequest, normalize_performance_period
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.read_only_evidence import open_performance_query_repo
from src.application.performance.service import build_option_period_performance
from src.application.performance.evaluation_reconciliation import SOURCE_KINDS
from test_performance_service_v2 import _ms
from test_performance_evaluation import account_facts


def _option(identity, kind, at, *, symbol="SYNTH", option_type="put", strike="95", side="short", price="0", fee="0", target=None, settlement=None, contracts=1, expiration="2026-10-30"):
    raw = {"side": ("sell" if side == "short" else "buy") if kind == "open" else ("buy" if side == "short" else "sell"),
           "fee_provenance": {"basis": "actual", "amount": fee, "source": "synthetic"}}
    if kind == "open" and side == "short":
        raw["strategy"] = "csp" if option_type == "put" else "cc"
    if settlement is not None:
        raw["stock_settlement"] = settlement
    return TradeEvent(event_id=identity, event_type=kind, event_time_ms=_ms(at),
        contract_key=ContractKey.from_values(broker="futu", account="lx", underlying_symbol=symbol,
                                             option_type=option_type, strike=strike, expiration_ymd=expiration),
        contracts=contracts, price=Decimal(price), fees=Decimal(fee), currency="CNY", multiplier=100, source="synthetic",
        lot_id=identity if kind == "open" else None, target_lot_id=target, raw_payload=raw)


def hand_fixture(tmp_path):
    path = tmp_path / "output_shared/state/option_positions.sqlite3"
    writer = SQLiteOptionPositionsRepository(path)
    period = normalize_performance_period(PeriodRequest(period="month", month="2026-09"))
    active = TradeEvent(event_id="active", event_type="open", event_time_ms=_ms("2026-08-20T10:00:00"),
        contract_key=ContractKey.from_values(broker="futu", account="lx", underlying_symbol="AAPL", asset_type="stock",
                                             option_type=None, strike=None, expiration_ymd=None),
        contracts=Decimal(10), price=Decimal(100), currency="CNY", source="synthetic", lot_id="active", asset_type="stock",
        raw_payload={"side": "buy", "acquisition_method": "active_buy", "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}})
    from dataclasses import replace
    long = _option("long", "open", "2026-08-20T10:00:00", symbol="MSFT", option_type="call", strike="100", side="long", price="0.8")
    long = replace(long, raw_payload={**long.raw_payload, "strategy": "other"})
    carry = _option("carry", "open", "2026-08-20T10:00:00", symbol="NVDA", strike="100", price="1")
    put = _option("put", "open", "2026-09-05T10:00:00", price="2", fee="3")
    assigned = _option("assigned", "assignment", "2026-09-10T10:00:00", target="put", settlement={
        "side": "buy", "shares": 100, "price": "95", "currency": "CNY", "fees": "0",
        "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}})
    call = _option("cc", "open", "2026-09-12T10:00:00", option_type="call", strike="100", price="0.9", fee="1")
    events = [active, long, carry, put, assigned, call,
              _option("carry-close", "close", "2026-09-15T10:00:00", symbol="NVDA", strike="100", price="0.6", target="carry"),
              _option("cc-close", "close", "2026-09-20T10:00:00", option_type="call", strike="100", price="0.3", fee="2", target="cc")]
    for event in events:
        writer.upsert_trade_event(event)
    facts = account_facts(period.effective_start_at_ms, period.effective_end_exclusive_at_ms)
    facts["external_cash_flows"][0]["at_ms"] = _ms("2026-09-15T12:00:00")
    scope = {"account": "lx", "broker": "futu", "currency": "CNY", "evidence_refs": ["synthetic-book"]}
    marks = []
    for instrument, at, price in [
        (StockInstrumentKey("AAPL", "CNY"), period.effective_start_at_ms, "100"),
        (StockInstrumentKey("AAPL", "CNY"), period.effective_end_exclusive_at_ms, "105"),
        (StockInstrumentKey("SYNTH", "CNY"), period.effective_end_exclusive_at_ms, "94"),
        (OptionInstrumentKey.from_contract_key(long.contract_key, currency="CNY", multiplier=100), period.effective_start_at_ms, "0.8"),
        (OptionInstrumentKey.from_contract_key(long.contract_key, currency="CNY", multiplier=100), period.effective_end_exclusive_at_ms, "1.1"),
        (OptionInstrumentKey.from_contract_key(carry.contract_key, currency="CNY", multiplier=100), period.effective_start_at_ms, "0.8")]:
        marks.append({**scope, "fact_id": f"mark-{len(marks)}", "instrument_key": instrument.instrument_key,
                      "price_basis": "broker_book", "effective_at_ms": at, "price": price})
    facts["supplemental_valuation_marks"] = marks
    facts["corporate_actions_and_income"] = [
        {**scope, "kind": "coverage", "all_stock_lots": True, "status": "completeness_proven", "covered_kinds": ["dividend"],
         "start_at_ms": _ms("2026-08-01T00:00:00"), "end_exclusive_at_ms": _ms("2026-11-01T00:00:00")},
        {**scope, "kind": "dividend_entitlement", "stock_lot_id": "active", "entitlement_id": "D1", "net_amount": "10",
         "net_amount_verified": True, "at_ms": _ms("2026-09-25T10:00:00")},
        {**scope, "kind": "interest", "fact_id": "interest", "net_amount": "6", "amount_verified": True,
         "recognition": "booked", "at_ms": _ms("2026-09-26T10:00:00")},
        {**scope, "kind": "fund_period", "fact_id": "fund", "start_at_ms": period.effective_start_at_ms,
         "end_exclusive_at_ms": period.effective_end_exclusive_at_ms, "opening_value": "0", "closing_value": "504",
         "redemptions": "0", "subscriptions": "500", "distributions": "0", "fees_not_included": "0",
         "cashflows_complete": True, "fees_verified": True, "amount_verified": True},
        {**scope, "kind": "account_source_coverage", "status": "completeness_proven", "complete_for": sorted(SOURCE_KINDS),
         "assets_currency": "CNY", "fx_activity": "none", "start_at_ms": period.effective_start_at_ms,
         "end_exclusive_at_ms": period.effective_end_exclusive_at_ms}]
    evidence = tmp_path / "hand-evidence.json"
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", **facts}))
    return writer, period, evidence


def test_accounting_274_and_no_154_plus_57_double_count(tmp_path, monkeypatch):
    writer, period, evidence = hand_fixture(tmp_path)
    report = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        config_key="us", configured_accounts=["lx"], basis="evaluation", evidence_file=evidence)
    account = report["accounting"]["equity"]["accounts"][0]
    assert report["perspectives"]["wheel"] == []
    assert report["perspectives"]["wheel_coverage"]["status"] == "not_applicable"
    assert account["net_pnl"]["value"] == "274"
    option_total = report["accounting"]["contributions"]["option"]["by_currency"]["CNY"]
    assert Decimal(option_total["value"]) == 304
    assert Decimal(option_total["net_cashflow"]) == 194
    assert Decimal(option_total["opening_signed_value"]) == 0
    assert Decimal(option_total["closing_signed_value"]) == 110
    assert abs(Decimal(account["twr"]["value"]) - Decimal("0.019613")) < Decimal("0.000001")
    rows = report["accounting"]["contributions"]["account_reconciliation"]
    assert Decimal(rows[0]["source_total"]["value"]) == 274
    assert rows[0]["residual"]["value"] == "0.00" or Decimal(rows[0]["residual"]["value"]) == 0
    assert rows[0]["reconciled"] is True and rows[0]["wheel_added"] is False
    stock = report["accounting"]["contributions"]["assigned_stock"]["lots"][0]
    assert Decimal(stock["period_stock_pnl"]["value"]) == -100
    csp_put = next(r for r in report["accounting"]["contributions"]["option_lots"] if r["lot_id"] == "put")
    cc = next(r for r in report["accounting"]["contributions"]["option_lots"] if r["lot_id"] == "cc")
    assert Decimal(csp_put["period_pnl"]["value"]) + Decimal(stock["period_stock_pnl"]["value"]) == 97
    assert Decimal(cc["period_pnl"]["value"]) == 57
    assert Decimal(csp_put["period_pnl"]["value"]) + Decimal(stock["period_stock_pnl"]["value"]) + Decimal(cc["period_pnl"]["value"]) == 154
    from src.application.performance import query_http
    from src.infrastructure.option_performance_client import query_option_performance
    from test_performance_query_service import TOKEN, _running
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    cfg = {"accounts": ["lx"], "portfolio": {}}
    monkeypatch.setattr(query_http, "load_runtime_config", lambda **kw: (tmp_path / "config.json", cfg))
    monkeypatch.setattr(query_http, "resolve_public_data_config_path", lambda *a: tmp_path / "data.json")
    server = query_http.create_performance_query_server(config_key="us", config_path=tmp_path / "config.json",
                                                       token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        remote, _, _ = query_option_performance({"basis": "evaluation", "period": "month", "month": "2026-09"}, url=url, token=TOKEN)
    assert remote == report
    # The actual CLI parser/handler also reaches the original query and service;
    # only local fixture configuration and read-only repository selection differ.
    from src.interfaces.cli import option_performance as cli
    from src.interfaces.cli.main import parse_args
    monkeypatch.setattr(cli, "load_runtime_config", lambda **kw: (tmp_path / "config.json", cfg))
    monkeypatch.setattr(cli, "resolve_public_data_config_path", lambda *a: tmp_path / "data.json")
    monkeypatch.setattr(cli, "open_performance_query_ledger_from_data_config", lambda **kw: (writer.db_path, open_performance_query_repo(writer.db_path)))
    parsed = parse_args(["option-performance", "report", "--basis", "evaluation", "--period", "month", "--month", "2026-09", "--evidence-file", str(evidence)])
    assert cli.handle_option_performance_command(parsed) == report


def test_multiple_rolls_are_one_complete_cycle(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "roll.sqlite3")
    for event in [_option("p1", "open", "2026-09-01T10:00:00", price="2"),
                  _option("x1", "close", "2026-09-05T10:00:00", price="3", target="p1"),
                  _option("p2", "open", "2026-09-05T10:01:00", price="4"),
                  _option("x2", "close", "2026-09-10T10:00:00", price="5", target="p2"),
                  _option("p3", "open", "2026-09-10T10:01:00", price="6"),
                  _option("x3", "close", "2026-09-20T10:00:00", price="1", target="p3")]:
        writer.upsert_trade_event(event)
    evidence = tmp_path / "roll.json"
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "roll_step_links": [
        {"fact_id": "r1", "close_event_id": "x1", "open_event_id": "p2", "evidence_refs": ["synthetic"]},
        {"fact_id": "r2", "close_event_id": "x2", "open_event_id": "p3", "evidence_refs": ["synthetic"]}]}))
    report = build_option_period_performance(open_performance_query_repo(writer.db_path),
        period=normalize_performance_period(PeriodRequest(period="month", month="2026-09")),
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
    cycle = report["analysis"]["trade_quality"]["cycles"][0]
    assert cycle["sample_n"] == 1 and cycle["wins"] == 1
    assert Decimal(cycle["expectancy"]["value"]) == 300
    sample = report["analysis"]["trade_quality"]["sample_groups"][0]["samples"][0]
    assert sample["source_open_event_id"] == "p1"
    assert sample["terminal_event_id"] == "x3"


def test_unattributed_stock_does_not_block_no_wheel_account_or_active_stock(tmp_path):
    writer, period, evidence = hand_fixture(tmp_path)
    # This native purchase has no acquisition/strategy ownership declaration.
    event = TradeEvent(event_id="unknown-stock", event_type="open", event_time_ms=_ms("2026-08-20T10:00:00"),
        contract_key=ContractKey.from_values(broker="futu", account="lx", underlying_symbol="BABA", asset_type="stock",
                                             option_type=None, strike=None, expiration_ymd=None),
        contracts=Decimal(10), price=Decimal(100), currency="CNY", source="synthetic", lot_id="unknown-stock", asset_type="stock",
        raw_payload={"side": "buy", "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}})
    writer.upsert_trade_event(event)
    facts = json.loads(evidence.read_text())
    for observation in facts["account_equity_observations"]:
        if observation["at_ms"] == period.effective_end_exclusive_at_ms:
            observation["net_equity"] = str(Decimal(observation["net_equity"]) + 10)
    scope = {"account": "lx", "broker": "futu", "currency": "CNY", "evidence_refs": ["synthetic"]}
    facts["supplemental_valuation_marks"] += [{**scope, "fact_id": f"unknown-{at}", "price_basis": "broker_book",
        "instrument_key": StockInstrumentKey("BABA", "CNY").instrument_key, "effective_at_ms": at, "price": price}
        for at, price in [(period.effective_start_at_ms, "100"), (period.effective_end_exclusive_at_ms, "101")]]
    evidence.write_text(json.dumps(facts))
    report = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence, eval_view="gaps", eval_strategy="unattributed")
    assert report["accounting"]["equity"]["accounts"][0]["net_pnl"]["value"] == "284"
    assert report["accounting"]["contributions"]["account_reconciliation"][0]["reconciled"] is True
    unknown = next(r for r in report["accounting"]["contributions"]["sources"] if r["fact_id"] == "stock:unknown-stock")
    custody = next(r for r in report["detail"]["rows"] if r["fact_id"] == "stock:unknown-stock")
    assert custody["symbol"] == "BABA" and custody["account_only"] is True
    assert custody["attribution"] == "unattributed" and Decimal(custody["value"]["value"]) == 10
    assert unknown["strategy"] == "unattributed" and Decimal(unknown["value"]["value"]) == 10
    assert next(r for r in report["accounting"]["contributions"]["strategies"] if r["strategy"] == "active_stock")["period_pnl"]["value"] is not None
    assert report["perspectives"]["wheel"] == []
    assert report["perspectives"]["wheel_coverage"]["status"] == "not_applicable"


def test_actual_adjusted_delivery_is_separate_from_option_pricing_multiplier(tmp_path):
    from dataclasses import replace
    for symbol, currency in [("HK.00700", "HKD"), ("US.AAPL", "USD")]:
        writer = SQLiteOptionPositionsRepository(tmp_path / f"{currency}.sqlite3")
        opened = replace(_option("put", "open", "2026-09-05T10:00:00", symbol=symbol, price="2"), currency=currency)
        assigned = replace(_option("assignment", "assignment", "2026-09-10T10:00:00", symbol=symbol, target="put", settlement={
            "side": "buy", "shares": 150, "price": "95", "currency": currency, "fees": "0",
            "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}}), currency=currency)
        writer.upsert_trade_event(opened)
        writer.upsert_trade_event(assigned)
        evidence = tmp_path / f"{currency}.json"
        evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", "settlement_confirmations": [
            {"kind": "contract_terms", "source_trade_event_id": "put", "delivery_shares_per_contract": 150, "evidence_refs": ["independent-adjusted-contract"]}]}))
        report = build_option_period_performance(open_performance_query_repo(writer.db_path),
            period=normalize_performance_period(PeriodRequest(period="month", month="2026-09")),
            configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
        stock = report["accounting"]["contributions"]["assigned_stock"]["lots"][0]
        assert Decimal(str(stock["shares_opened"])) == 150
        assert Decimal(str(stock["stock_cost_basis_total"])) == 14250
        option = report["accounting"]["contributions"]["option_lots"][0]
        assert Decimal(option["period_pnl"]["value"]) == 200  # pricing multiplier remains 100


def test_cc_opportunity_cost_does_not_require_original_stock_cost(tmp_path):
    from dataclasses import replace
    writer = SQLiteOptionPositionsRepository(tmp_path / "cc.sqlite3")
    opened = replace(_option("cc", "open", "2026-09-10T10:00:00", symbol="US.AAPL", option_type="call", strike="100", price="1", expiration="2026-09-25"), currency="USD")
    assigned = replace(_option("called", "assignment", "2026-09-20T10:00:00", symbol="US.AAPL", option_type="call", strike="100", target="cc", expiration="2026-09-25", settlement={
        "side": "sell", "shares": 100, "price": "100", "currency": "USD", "fees": "0",
        "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}}), currency="USD")
    writer.upsert_trade_event(opened)
    writer.upsert_trade_event(assigned)
    expiry_at = _ms("2026-09-25T20:00:00")
    scope = {"account": "lx", "broker": "futu", "currency": "USD", "evidence_refs": ["synthetic"]}
    facts = {"schema_version": "performance_evaluation_evidence.v1", "corporate_actions_and_income": [
        {**scope, "kind": "cc_comparison", "source_trade_event_id": "called", "expiry_at_ms": expiry_at,
         "expiry_cutoff_verified": True, "calendar_evidence_refs": ["synthetic-calendar"], "income_paths_verified": True,
         "called_path_dividend_net": "0", "called_path_interest_net": "0", "hold_dividend_net": "0"}],
        "supplemental_valuation_marks": [{**scope, "fact_id": "expiry-price", "instrument_key": StockInstrumentKey("AAPL", "USD").instrument_key,
            "price_basis": "broker_book", "effective_at_ms": expiry_at, "balance_boundary": "after_events", "price": "110"}]}
    evidence = tmp_path / "cc.json"
    evidence.write_text(json.dumps(facts))
    report = build_option_period_performance(open_performance_query_repo(writer.db_path),
        period=normalize_performance_period(PeriodRequest(period="month", month="2026-09")),
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
    opportunity = report["analysis"]["trade_quality"]["details"]["cc_opportunity_cost"][0]
    assert Decimal(opportunity["net_opportunity_cost"]["value"]) == 900
    assert opportunity["original_stock_cost_required"] is False and opportunity["deducted_from_account_pnl"] is False


def test_pending_terminal_cause_never_counts_as_a_winner(tmp_path):
    from dataclasses import replace
    writer = SQLiteOptionPositionsRepository(tmp_path / "pending.sqlite3")
    writer.upsert_trade_event(_option("p", "open", "2026-09-01T10:00:00", price="2"))
    closed = _option("x", "close", "2026-09-15T10:00:00", target="p", price="0.5")
    writer.upsert_trade_event(replace(closed, raw_payload={**closed.raw_payload, "close_type": "cause_pending"}))
    report = build_option_period_performance(open_performance_query_repo(writer.db_path),
        period=normalize_performance_period(PeriodRequest(period="month", month="2026-09")),
        configured_accounts=["lx"], config_key="us", basis="evaluation")
    cycle = report["analysis"]["trade_quality"]["cycles"][0]
    assert cycle["wins"] == 0 and cycle["pending_n"] == 1 and cycle["sample_n"] == 0


def test_sources_are_account_scoped_and_malformed_ids_do_not_block_account(tmp_path):
    writer, period, evidence = hand_fixture(tmp_path)
    facts = json.loads(evidence.read_text())
    scope = {"broker": "futu", "currency": "CNY", "evidence_refs": ["synthetic"], "at_ms": _ms("2026-09-25T10:00:00")}
    facts["corporate_actions_and_income"] += [
        {**scope, "account": "sy", "kind": "dividend_entitlement", "stock_lot_id": "active", "entitlement_id": "D1", "net_amount": "50", "net_amount_verified": True},
        *[{**scope, "account": account, "kind": "interest", "fact_id": "shared-interest", "recognition": "booked", "net_amount": "2", "amount_verified": True} for account in ("lx", "sy")],
        {**scope, "account": "lx", "kind": "interest", "fact_id": ["bad"], "net_amount": "7", "amount_verified": True},
        {**scope, "account": "sy", "kind": "dividend_entitlement", "stock_lot_id": ["bad"], "entitlement_id": "bad", "net_amount": "7", "net_amount_verified": True}]
    stock_mark = next(r for r in facts["supplemental_valuation_marks"] if r["instrument_key"] == StockInstrumentKey("SYNTH", "CNY").instrument_key)
    facts["supplemental_valuation_marks"].append({**stock_mark, "fact_id": ["bad-id"]})
    evidence.write_text(json.dumps(facts))
    report = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        configured_accounts=["lx", "sy"], config_key="us", basis="evaluation", evidence_file=evidence)
    assert report["accounting"]["equity"]["accounts"][0]["net_pnl"]["value"] == "274"
    sources = report["accounting"]["contributions"]["sources"]
    assert next(r for r in sources if r["account"] == "sy" and r["fact_id"] == "unattributed-dividend:D1")["value"]["value"] == "50"
    assert [r["value"]["value"] for r in sources if r["fact_id"] == "shared-interest"] == ["2", "2"]
    assert sum(r["value"]["value"] is None for r in sources) >= 2


def test_delivery_terms_cannot_be_inferred_from_corrupt_settlement(tmp_path):
    writer, period, evidence = hand_fixture(tmp_path)
    # A supplied contract proof must agree with canonical actual settlement shares.
    facts = json.loads(evidence.read_text())
    facts["settlement_confirmations"] = [{"kind": "contract_terms", "source_trade_event_id": "put",
        "delivery_shares_per_contract": 200, "evidence_refs": ["independent-terms"]}]
    evidence.write_text(json.dumps(facts))
    report = build_option_period_performance(open_performance_query_repo(writer.db_path), period=period,
        configured_accounts=["lx"], config_key="us", basis="evaluation", evidence_file=evidence)
    assert report["accounting"]["equity"]["accounts"][0]["net_pnl"]["value"] == "274"
    assigned = report["accounting"]["contributions"]["assigned_stock"]
    assert assigned.get("coverage", {}).get("value") is None and not assigned.get("lots")
    assert report["accounting"]["contributions"]["strategy_coverage"]["value"] is None
    csp = next(r for r in report["accounting"]["contributions"]["strategies"] if r["strategy"] == "csp")
    assert csp["period_pnl"]["value"] is None


def test_wheel_two_period_design_accounting_and_independent_cycles(tmp_path):
    from dataclasses import replace
    from domain.domain.performance.evaluation_window import EvaluationWindow
    writer = SQLiteOptionPositionsRepository(tmp_path / "wheel.sqlite3")
    left, middle, right = _ms("2026-09-01T00:00:00"), _ms("2026-10-01T00:00:00"), _ms("2026-10-31T00:00:00")
    periods = [EvaluationWindow("statement", left, middle), EvaluationWindow("statement", middle, right)]
    active = TradeEvent(event_id="active", event_type="open", event_time_ms=_ms("2026-08-20T10:00:00"),
        contract_key=ContractKey.from_values(broker="futu", account="lx", underlying_symbol="SYNTH", asset_type="stock", option_type=None, strike=None, expiration_ymd=None),
        contracts=Decimal(100), price=Decimal(100), currency="CNY", source="synthetic", lot_id="active", asset_type="stock",
        raw_payload={"side": "buy", "acquisition_method": "active_buy", "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}})
    stock_lot = assigned_stock_lot_id_for_event("assigned")
    put = _option("put", "open", "2026-09-02T10:00:00", contracts=2, price="2.03", fee="6", expiration="2026-09-25")
    assignment = _option("assigned", "assignment", "2026-09-10T10:00:00", target="put", expiration="2026-09-25", settlement={
        "side": "buy", "shares": 100, "price": "95", "currency": "CNY", "fees": "2", "fee_provenance": {"basis": "actual", "amount": "2", "source": "synthetic"}})
    expiry = _option("expired", "expire_close", "2026-09-25T16:00:00", target="put", expiration="2026-09-25")
    cc1 = _option("cc1", "open", "2026-09-12T10:00:00", option_type="call", strike="100", price="1.23", fee="3")
    cc2 = _option("cc2", "open", "2026-10-10T10:00:00", option_type="call", strike="100", price="1.5")
    cc1 = replace(cc1, raw_payload={**cc1.raw_payload, "source_stock_lot_id": stock_lot})
    cc2 = replace(cc2, raw_payload={**cc2.raw_payload, "source_stock_lot_id": stock_lot})
    delivery = _option("called", "assignment", "2026-10-25T10:00:00", option_type="call", strike="100", target="cc2", settlement={
        "side": "sell", "shares": 100, "price": "100", "currency": "CNY", "fees": "3", "target_stock_lot_id": stock_lot,
        "fee_provenance": {"basis": "actual", "amount": "3", "source": "synthetic"}})
    fresh = _option("put2", "open", "2026-10-30T10:00:00", strike="98", price="1.8", expiration="2026-11-30")
    for event in [active, put, assignment, expiry, cc1,
                  _option("cc1-close", "close", "2026-09-20T10:00:00", option_type="call", strike="100", target="cc1", price="0.6"), cc2, delivery, fresh]:
        writer.upsert_trade_event(event)
    scope = {"account": "lx", "broker": "futu", "currency": "CNY", "evidence_refs": ["synthetic"]}
    facts = {"physical_account_bindings": [scope], "external_cash_flows": [],
             "account_equity_observations": [{**scope, "at_ms": at, "net_equity": value, "net_equity_verified": True, "balance_boundary": "before_events"}
                                             for at, value in [(left, "30000"), (middle, "29758"), (right, "31340")]],
             "cash_flow_completeness_proofs": [{**scope, "start_at_ms": p.effective_start_at_ms, "end_exclusive_at_ms": p.effective_end_exclusive_at_ms,
                                                "status": "completeness_proven", "external_security_transfers": "none"} for p in periods]}
    income = [{**scope, "kind": "coverage", "all_stock_lots": True, "status": "completeness_proven", "covered_kinds": ["dividend"],
               "start_at_ms": _ms("2026-08-01T00:00:00"), "end_exclusive_at_ms": _ms("2026-12-01T00:00:00")},
              {**scope, "kind": "dividend_entitlement", "stock_lot_id": stock_lot, "entitlement_id": "D1", "net_amount": "15", "net_amount_verified": True,
               "at_ms": _ms("2026-10-05T10:00:00")}]
    income += [{**scope, "kind": "account_source_coverage", "status": "completeness_proven", "complete_for": sorted(SOURCE_KINDS),
                "assets_currency": "CNY", "fx_activity": "none", "start_at_ms": p.effective_start_at_ms, "end_exclusive_at_ms": p.effective_end_exclusive_at_ms} for p in periods]
    facts["corporate_actions_and_income"] = income
    facts["supplemental_valuation_marks"] = [{**scope, "fact_id": str(at), "instrument_key": StockInstrumentKey("SYNTH", "CNY").instrument_key,
                                            "price_basis": "broker_book", "effective_at_ms": at, "price": price} for at, price in [(left, "100"), (middle, "94"), (right, "102")]]
    facts["supplemental_valuation_marks"].append({**scope, "fact_id": "put2-end", "instrument_key": OptionInstrumentKey.from_contract_key(fresh.contract_key, currency="CNY", multiplier=100).instrument_key,
                                                "price_basis": "broker_book", "effective_at_ms": right, "price": "1.6"})
    facts["wheel_metadata"] = [{**scope, "wheel_instance_id": "W1", "symbol": "SYNTH", "option_bindings": [
        {"open_event_id": "put", "branch_id": "B1", "delivery_shares_per_contract": "100", "evidence_refs": ["binding"]},
        *[{"open_event_id": identity, "branch_id": identity, "source_branch_id": "B1", "source_put_open_event_id": "put", "source_stock_lot_id": stock_lot,
           "delivery_shares_per_contract": "100", "evidence_refs": ["binding"]} for identity in ("cc1", "cc2")],
        {"open_event_id": "put2", "branch_id": "B2", "delivery_shares_per_contract": "100", "evidence_refs": ["binding"]}]}]
    evidence = tmp_path / "wheel.json"
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1", **facts}))
    reports = [build_option_period_performance(open_performance_query_repo(writer.db_path), period=p, config_key="us",
               configured_accounts=["lx"], basis="evaluation", evidence_file=evidence) for p in periods]
    for report, account_pnl, wheel_pnl in zip(reports, [-242, 1582], [358, 782]):
        assert Decimal(report["accounting"]["equity"]["accounts"][0]["net_pnl"]["value"]) == account_pnl
        assert report["accounting"]["contributions"]["account_reconciliation"][0]["reconciled"] is True
        view = report["perspectives"]["wheel"][0]
        assert sum(Decimal(r["period_pnl"]["value"]) for r in view["rounds"]) == wheel_pnl
    first, second = [r["perspectives"]["wheel"][0] for r in reports]
    assert first["rounds"][0]["win_eligible"] is False
    assert Decimal(second["rounds"][0]["cycle_pnl"]["value"]) == 1120
    assert second["rounds"][0]["win"] is True
    assert second["rounds"][1]["win_eligible"] is False
    csp_first = next(r for r in reports[0]["analysis"]["trade_quality"]["cycles"] if r["strategy"] == "csp")
    assert csp_first["wins"] == 1 and csp_first["open_n"] == 1
    first_samples = next(g for g in reports[0]["analysis"]["trade_quality"]["sample_groups"] if g["strategy"] == "csp")["samples"]
    later_samples = next(g for g in reports[1]["analysis"]["trade_quality"]["sample_groups"] if g["strategy"] == "csp")["samples"]
    assert first_samples[0]["contracts"] == later_samples[0]["contracts"] == 1
    assert first_samples[0]["sample_id"] != later_samples[0]["sample_id"]
