"""Synthetic physical accounts through the same read-only service as production consumers."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json

import pytest

from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import StockInstrumentKey
from src.application.ledger.read_only_evidence import open_performance_query_repo
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.performance.evaluation_reconciliation import SOURCE_KINDS
from src.application.performance.service import build_option_period_performance
from test_evaluation_hand_calculation import _option, _ms

DAY = 86400000
START = _ms("2026-01-01T00:00:00")
END = START + DAY * 30
WINDOW = EvaluationWindow("statement", START, END)
BATCH = assigned_stock_lot_id_for_event("assignment")
SCOPE = {"account": "lx", "broker": "futu", "currency": "USD", "evidence_refs": ["synthetic-statement"]}


def option(identity, kind, day, *, account="lx", currency="USD", strategy="explicit", **kwargs):
    event = _option(identity, kind, "2026-01-01T00:00:00", **kwargs)
    payload = dict(event.raw_payload)
    if strategy is None:
        payload.pop("strategy", None)
    elif strategy != "explicit":
        payload["strategy"] = strategy
    return replace(event, currency=currency, raw_payload=payload, contract_key=replace(event.contract_key, account=account),
                   event_time_ms=START + day * DAY)


def segments():
    common = {**SCOPE, "kind": "capital_segment", "interval_complete_verified": True,
              "occupation_complete_verified": True, "strategy_occupation_complete_verified": True,
              "net_equity_verified": True, "net_equity": "10000"}
    collateral = {"asset_id": "guarantee", "symbol": "SYNTH", "occupied_value": "9500", "evidence_refs": ["pledge"],
                  "strategy_exposures": [{"strategy": "csp", "open_event_id": "put", "contracts": 1, "value": "9500"}]}
    shares = {"asset_id": "delivery", "stock_lot_id": BATCH, "symbol": "SYNTH", "shares": 100, "occupied_value": "9400",
              "valuation_verified": True, "unit_price": "94", "evidence_refs": ["inventory"],
              "strategy_exposures": [{"strategy": "csp", "open_event_id": "put", "shares": 100, "value": "9400"}]}
    covered = deepcopy(shares)
    covered["strategy_exposures"].append({"strategy": "cc", "open_event_id": "cc", "shares": 100, "value": "9400"})
    return [{**common, "start_at_ms": START + left * DAY, "end_exclusive_at_ms": START + right * DAY, "assets": assets}
            for left, right, assets in ((0, 10, []), (10, 20, [collateral]), (20, 21, [shares]),
                                       (21, 28, [covered]), (28, 30, [shares]))]


def example(tmp_path, *, mixed=False, batch=True, cc_fee=True, extra=False, capital=True):
    path = tmp_path / "output_shared/state/option_positions.sqlite3"
    writer = SQLiteOptionPositionsRepository(path)
    settlement = {"side": "buy", "shares": 100, "price": "95", "currency": "USD", "fees": "0",
                  "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}}
    events = [option("put", "open", 10, price="2", fee="3"),
              option("assignment", "assignment", 20, target="put", settlement=settlement if batch else None),
              option("cc", "open", 21, option_type="call", strike="100", price=".90", fee="1"),
              option("close", "close", 28, option_type="call", strike="100", price=".30", fee="2", target="cc")]
    if not cc_fee:
        events[-1] = replace(events[-1], raw_payload={"side": "buy",
            "fee_provenance": {"basis": "missing", "source": "test", "reason": "not reported"}})
    if extra:
        events.extend([option("extra", "open", 11, symbol="EXTRA", price=".50", strategy=None if extra is True else extra),
                       option("exit", "close", 19, symbol="EXTRA", target="extra", price=".20")])
    holder = "lx" if mixed else "sy"
    active = TradeEvent(event_id="active", lot_id="active", event_type="open", event_time_ms=START - DAY,
        contract_key=ContractKey.from_values(broker="futu", account=holder, underlying_symbol="SYNTH", asset_type="stock",
                                              option_type=None, strike=None, expiration_ymd=None),
        contracts=Decimal(10), price=Decimal(74), currency="USD", source="synthetic", asset_type="stock",
        raw_payload={"side": "buy", "acquisition_method": "active_buy",
                     "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}})
    for event in [active, *events]:
        writer.upsert_trade_event(event)
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [],
             "account_equity_observations": [], "cash_flow_completeness_proofs": [],
             "external_cash_flows": [{**SCOPE, "fact_id": "deposit", "at_ms": START + 12 * DAY,
                                      "amount": "2000", "boundary_verified": True}],
             "corporate_actions_and_income": [], "supplemental_valuation_marks": [],
             "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": identity,
                                            "delivery_shares_per_contract": 100} for identity in ("put", "cc")]}
    if capital:
        facts["cross_broker_asset_snapshots"] = segments()
    increment = 30 if extra else 0
    accounts = [("lx", 10000, 12354 + increment)] if mixed else [("lx", 9000, 11154 + increment), ("sy", 1000, 1200)]
    for account, opening, closing in accounts:
        scope = {**SCOPE, "account": account}
        facts["physical_account_bindings"].append(scope)
        facts["account_equity_observations"].extend({**scope, "at_ms": at, "net_equity": str(amount),
            "net_equity_verified": True, "balance_boundary": "before_events"} for at, amount in [(START, opening), (END, closing)])
        facts["cash_flow_completeness_proofs"].append({**scope, "start_at_ms": START, "end_exclusive_at_ms": END,
                                                      "status": "completeness_proven", "external_security_transfers": "none"})
        facts["corporate_actions_and_income"].extend([
            {**scope, "kind": "coverage", "all_stock_lots": True, "status": "completeness_proven", "covered_kinds": ["dividend"],
             "start_at_ms": START - DAY, "end_exclusive_at_ms": END + DAY},
            {**scope, "kind": "account_source_coverage", "status": "completeness_proven", "complete_for": sorted(SOURCE_KINDS),
             "assets_currency": "USD", "fx_activity": "none", "start_at_ms": START, "end_exclusive_at_ms": END}])
        for at, price in ((START, 74), (END, 94)):
            facts["supplemental_valuation_marks"].append({**scope, "fact_id": f"{account}-{at}", "effective_at_ms": at,
                "instrument_key": StockInstrumentKey("SYNTH", "USD").instrument_key, "price_basis": "broker_book", "price": price})
    return writer, facts


def report(writer, facts=None, *, period=WINDOW, accounts=("lx", "sy"), **options):
    evidence = None
    if facts is not None:
        evidence = writer.db_path.parent / "synthetic.json"
        evidence.write_text(json.dumps(facts))
    return build_option_period_performance(open_performance_query_repo(writer.db_path), basis="evaluation",
        configured_accounts=accounts, config_key=options.pop("config_key", "us"), period=period, evidence_file=evidence, **options)


def val(row, key):
    return Decimal(row[key]["value"])


@pytest.mark.parametrize("mixed", [True, False])
def test_real_query_whole_strategy_without_wheel(tmp_path, mixed):
    writer, facts = example(tmp_path, mixed=mixed)
    result = report(writer, facts)
    assert result["schema_version"] == "performance_evaluation.report.v2" and "modules" not in result
    assert not result["perspectives"]["wheel"]
    home, = result["homepage"]
    accounts = result["accounting"]["equity"]["accounts"]
    assert sum(val(row, "net_pnl") for row in accounts) == 354
    assert accounts[0]["twr"]["value"] is None
    source = result["accounting"]["contributions"]
    assert all(row["reconciled"] for row in source["account_reconciliation"])
    assert val(source["option"]["by_currency"], "USD") == 254
    assert val(home["earnings"], "net_pnl") == val(home["earnings"], "verified_subtotal") == 154
    assert val(home["earnings"], "realized_including_income") == 254
    assert val(home["earnings"], "unrealized_change") == -100
    assert home["earnings"]["net_pnl_cny"]["value"] is None
    assert {r["strategy"]: val(r, "net_pnl") for r in home["by_strategy"]} == {"csp": 97, "cc": 57}
    assert home["trade_quality"]["closed_n"] == home["trade_quality"]["open_n"] == 1
    assert home["risk"]["sharpe"]["missing_reasons"] == ["independent_strategy_daily_returns_missing"]
    capital = home["capital_efficiency"]
    assert Decimal(capital["holding_days"]) == 20 and Decimal(capital["elapsed_days"]) == 30
    assert Decimal(capital["capital_days"]) == 189000
    assert val(capital, "full_period_average") == 6300
    assert val(capital, "holding_period_average") == 9450
    assert val(capital, "full_period_return") == Decimal(154) / 6300
    assert val(capital, "holding_period_return") == Decimal(154) / 9450
    gaps = report(writer, facts, eval_view="gaps")["detail"]
    assert not gaps["rows"]
    assert {r["indicator"] for r in gaps["metric_gaps"]} == {"strategy_sharpe", "net_pnl_cny"}
    strategy = {row["strategy"]: row for row in report(writer, facts, eval_view="strategy")["detail"]["rows"]}
    assert val(strategy["cc"]["capital_efficiency"], "holding_period_average") == 9400
    assert val(strategy["csp"]["capital_efficiency"], "holding_period_average") == 9450
    symbol, = report(writer, facts, eval_view="symbol")["detail"]["rows"]
    assert symbol["symbol"] == "SYNTH" and val(symbol["earnings"], "net_pnl") == 154
    cycles = report(writer, facts, eval_view="cycle")["detail"]["rows"]
    assert {r["strategy"]: r["status"] for r in cycles} == {"csp": "open", "cc": "completed"}
    assert next(r for r in cycles if r["strategy"] == "csp")["closed_cycle_pnl"]["value"] is None


@pytest.mark.parametrize(("owner", "expected"), [(True, 184), ("csp", 184), ("other", 154)])
def test_extra_fill_does_not_change_account_by_ownership(tmp_path, owner, expected):
    writer, facts = example(tmp_path, extra=owner, capital=False)
    result = report(writer, facts, eval_view="gaps")
    assert sum(val(row, "net_pnl") for row in result["accounting"]["equity"]["accounts"]) == 384
    income = result["homepage"][0]["earnings"]
    assert val(income, "net_pnl") == expected and not result["detail"]["rows"]
    assert result["homepage"][0]["behavior"]["documented_lots"] == (3 if owner == "csp" else 2)
    if owner is True:
        extra, = [r for r in report(writer, facts, eval_view="trade")["detail"]["rows"] if r["open_event_id"] == "extra"]
        assert extra["intent"]["attribution"] == "pending" and val(extra, "value") == 30


@pytest.mark.parametrize(("defect", "known"), [("batch", 254), ("cc_fee", 97), ("mark", 254), ("dividend", 154)])
def test_gaps_leave_only_independently_proven_amounts(tmp_path, defect, known):
    writer, facts = example(tmp_path, batch=defect != "batch", cc_fee=defect != "cc_fee")
    if defect == "mark":
        facts["supplemental_valuation_marks"] = [r for r in facts["supplemental_valuation_marks"] if r["account"] != "lx"]
    if defect == "dividend":
        facts["corporate_actions_and_income"] = []
    result = report(writer, facts, eval_view="gaps")
    home, = result["homepage"]
    assert val(home["earnings"], "verified_subtotal") == known
    assert home["earnings"]["net_pnl"]["value"] is None
    assert home["capital_efficiency"]["full_period_return"]["value"] is None
    assert result["detail"]["rows"]
    assert sum(val(row, "net_pnl") for row in result["accounting"]["equity"]["accounts"]) == 354


def test_other_booked_amounts_are_not_apportioned_or_counted_twice(tmp_path):
    writer, facts = example(tmp_path)
    income = facts["corporate_actions_and_income"]
    earned = {**SCOPE, "kind": "interest", "fact_id": "earned", "amount_verified": True, "net_amount": "3",
              "at_ms": START + 25 * DAY, "recognition": "booked"}
    income.append(earned)
    assert val(report(writer, facts)["homepage"][0]["earnings"], "net_pnl") == 154
    earned.update(source_open_event_id="put", policy_allowed=True, attribution_verified=True, already_included=False)
    income.append(deepcopy(earned))
    income.append({**earned, "kind": "unattributed_fee", "amount": "3", "fact_id": "included",
                   "already_included": True, "source_event_id": "put"})
    result = report(writer, facts)
    assert val(result["homepage"][0]["earnings"], "net_pnl") == 157
    assert val(result["homepage"][0]["earnings"]["components"], "other_net_income") == 3
    income.append({**earned, "net_amount": "4"})
    conflicting = report(writer, facts)["homepage"][0]["earnings"]
    assert conflicting["net_pnl"]["value"] is None and val(conflicting, "verified_subtotal") == 154
    income.pop()
    income.append({**earned, "net_amount": None, "fact_id": "no-amount"})
    missing = report(writer, facts)["homepage"][0]["earnings"]
    assert missing["net_pnl"]["value"] is None and val(missing, "verified_subtotal") == 157


def test_missing_equity_and_active_price_do_not_spread_between_accounts(tmp_path):
    writer, facts = example(tmp_path)
    facts["supplemental_valuation_marks"] = [r for r in facts["supplemental_valuation_marks"] if r["account"] == "lx"]
    facts["account_equity_observations"].pop()
    facts["wheel_metadata"] = [{"wheel_instance_id": "incomplete", "account": "lx", "broker": "futu", "option_bindings": None}]
    result = report(writer, facts)
    assert val(result["homepage"][0]["earnings"], "net_pnl") == 154
    assert result["accounting"]["equity"]["accounts"][-1]["net_pnl"]["value"] is None
    assert result["perspectives"]["wheel_coverage"]["value"] is None
    # A separate account with an invalid assignment must not poison the first one.
    writer.upsert_trade_event(option("foreign-put", "open", 11, price="2", account="sy"))
    writer.upsert_trade_event(option("foreign-delivery", "assignment", 16, target="foreign-put", account="sy"))
    facts["settlement_confirmations"].append({**SCOPE, "account": "sy", "kind": "contract_terms",
        "source_trade_event_id": "foreign-put", "delivery_shares_per_contract": -1})
    grouped = report(writer, facts, eval_view="account")
    assert grouped["homepage"][0]["earnings"]["net_pnl"]["value"] is None
    rows = {r["account"]: r for r in grouped["detail"]["rows"]}
    assert val(rows["lx"]["earnings"], "net_pnl") == 154 and rows["sy"]["earnings"]["net_pnl"]["value"] is None
    assert val(report(writer, facts, account="lx")["homepage"][0]["earnings"], "net_pnl") == 154


def test_native_marks_and_fx_use_cash_instants_and_signed_endpoint(tmp_path):
    from domain.domain.performance.models import EvidenceEnvelope, FXRateFact, ValuationMarkFact
    from src.infrastructure.performance_evidence_sqlite import PerformanceEvidenceSQLiteRepository
    writer, facts = example(tmp_path)
    facts.pop("supplemental_valuation_marks")
    amount = StockInstrumentKey("SYNTH", "USD")
    mark = ValuationMarkFact(fact_id="end", instrument=amount, price="94", mark_kind="broker_book",
        effective_at_ms=END, observed_at_ms=END, source="broker_snapshot", source_id="synth-end",
        raw={"account": "lx", "broker": "futu", "price_basis": "broker_book"})
    rates = tuple(FXRateFact(fact_id=f"fx-{day}", base_currency="USD", quote_currency="CNY", rate=rate,
        rate_kind="spot", effective_at_ms=START + day * DAY, observed_at_ms=START + day * DAY,
        source="broker_book", source_id=f"fx-{day}") for day, rate in [(10, 7), (20, 7), (21, 7), (28, 7), (30, "7.1")])
    repo = PerformanceEvidenceSQLiteRepository(writer.db_path)
    repo.import_envelope(EvidenceEnvelope(valuation_marks=(mark,), fx_rates=rates), apply=True, migrated_at_ms=END)
    before = writer.db_path.read_bytes()
    result = report(writer, facts)
    income = result["homepage"][0]["earnings"]
    assert val(income, "net_pnl") == 154 and val(income, "net_pnl_cny") == 154 * 7 + 940
    unbound = report(writer, account="lx")["homepage"][0]
    assert unbound["earnings"]["net_pnl"]["value"] is None  # no dividend coverage
    assert val(unbound["earnings"], "verified_subtotal") == 154
    assert unbound["risk"]["sharpe"]["value"] is None
    assert unbound["capital_efficiency"]["holding_days"] is None
    assert writer.db_path.read_bytes() == before


def test_cross_year_restated_pnl_canonical_execution_and_void(tmp_path):
    from domain.domain.performance.models import OptionInstrumentKey
    w = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    opened = option("previous", "open", -12, price="2", fee="3")
    closed = option("current", "close", 10, price=".60", target="previous")
    w.upsert_trade_event(opened)
    w.upsert_trade_event(opened)
    w.upsert_trade_event(closed)
    key = OptionInstrumentKey.from_contract_key(opened.contract_key, currency="USD", multiplier=100)
    facts = {"schema_version": "performance_evaluation_evidence.v1", "supplemental_valuation_marks": [
        {**SCOPE, "fact_id": "at-year", "effective_at_ms": START, "instrument_key": key.instrument_key,
         "price_basis": "broker_book", "price": ".80"}]}
    past = report(w, facts, period=EvaluationWindow("statement", START - 31 * DAY, START))["homepage"][0]
    current = report(w, facts)["homepage"][0]
    assert val(past["earnings"], "net_pnl") == 117 and val(current["earnings"], "net_pnl") == 20
    assert val(current["behavior"], "net_pnl") == 20 and current["behavior"]["new_contracts"] == 0
    assert val(current["earnings"], "realized_including_income") == 137
    assert val(current["earnings"], "unrealized_change") == -117
    assert not past["trade_quality"]["closed_n"] and current["trade_quality"]["closed_n"] == 1
    w.upsert_trade_event(replace(closed, event_type="void", event_id="revoke", event_time_ms=END - 1,
                                 target_event_id="current", target_lot_id=None, contracts=0, price=0, raw_payload={}))
    voided = report(w, facts)["homepage"][0]
    assert voided["earnings"]["net_pnl"]["value"] is None
    assert voided["behavior"]["net_pnl"]["value"] is None and voided["behavior"]["open_contracts"] == 1
    assert voided["trade_quality"]["open_n"] == 1 and not voided["trade_quality"]["closed_n"]


def test_strategy_sharpe_independent_of_account_in_real_query(tmp_path):
    from test_evaluation_strategy_sharpe import daily_facts
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    writer.upsert_trade_event(option("put", "open", 10, price="1"))
    writer.upsert_trade_event(option("exit", "close", 11, price=".70", target="put"))
    cutoffs = [START + (day + 2 * (day // 5)) * DAY for day in range(61)]
    window = EvaluationWindow("statement", START, cutoffs[-1])
    source, rates = daily_facts(cutoffs)
    equity = Decimal("10000")
    observations, proofs = [], []
    for i, at in enumerate(cutoffs):
        if i:
            proofs.append({**SCOPE, "start_at_ms": cutoffs[i-1], "end_exclusive_at_ms": at,
                           "status": "completeness_proven", "external_security_transfers": "none"})
            equity *= Decimal("1.02") if i % 2 else Decimal(".99")
        observations.append({**SCOPE, "at_ms": at, "net_equity_verified": True,
                             "net_equity": str(equity), "balance_boundary": "before_events"})
    facts = {"schema_version": "performance_evaluation_evidence.v1", "strategy_daily_returns": [source],
             "physical_account_bindings": [{**SCOPE, "daily_cutoffs_ms": cutoffs, "calendar_evidence_refs": ["clock"]}],
             "account_equity_observations": observations, "cash_flow_completeness_proofs": proofs,
             "risk_free_rate_series": rates}
    result = report(writer, facts, period=window)
    ratio = result["homepage"][0]["risk"]["sharpe"]
    assert Decimal(ratio["value"]).quantize(Decimal(".001")) == Decimal(".787")
    account = result["analysis"]["account_sharpe"]["accounts"][0]["sharpe"]
    assert account["value"] is not None and account["value"] != ratio["value"]
    facts.pop("strategy_daily_returns")
    missing = report(writer, facts, period=window)
    assert missing["analysis"]["account_sharpe"]["accounts"][0]["sharpe"] == account
    assert missing["homepage"][0]["risk"]["sharpe"]["value"] is None
    assert val(missing["homepage"][0]["earnings"], "net_pnl") == 30


def test_verified_strategy_series_without_ledger_activity_has_no_invented_pnl(tmp_path):
    from test_evaluation_strategy_sharpe import daily_facts
    writer, _ = example(tmp_path)
    cutoffs = [START + (day + 2 * (day // 5)) * DAY for day in range(61)]
    source, rates = daily_facts(cutoffs, account="sy")
    period = EvaluationWindow("statement", START, cutoffs[-1])
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "strategy_daily_returns": [source], "risk_free_rate_series": rates}
    data = report(writer, facts, accounts=("sy",), period=period)
    home, = data["homepage"]
    assert home["earnings"]["net_pnl"]["value"] is None
    assert home["capital_efficiency"]["full_period_average"]["value"] is None
    assert val(home["risk"], "sharpe").quantize(Decimal("0.001")) == Decimal(".787")
    other, = report(writer, facts, accounts=("lx",), period=period)["homepage"]
    assert other["risk"]["sharpe"]["value"] is None


def test_trade_detail_traces_allocations_to_the_original_assignment(tmp_path):
    writer, facts = example(tmp_path)
    result = report(writer, facts, eval_view="trade", eval_strategy="csp")
    rows = {r["source_kind"]: r for r in result["detail"]["rows"]}
    put = rows["option"]
    assert put["open_event_id"] == "put" and put["option_type"] == "put" and put["expiration_ymd"]
    assert Decimal(put["multiplier"]) == 100 and Decimal(put["strike"]) == 95
    end, = put["terminals"]
    assert end["event_id"] == rows["stock"]["source_assignment_event_id"] == "assignment"
    assert end["kind"] == "assignment" and end["contracts"] == 1
    assert rows["stock"]["shares_remaining"] == 100
    assert rows["stock"]["stock_lot_id"] == rows["dividend"]["stock_lot_id"] == BATCH


@pytest.mark.parametrize(("first", "net", "status"), [(None, 100, "completed"), ("other", 200, "pending"), ("csp", 100, "completed")])
def test_roll_does_not_carry_pnl_from_an_unverified_or_other_strategy(tmp_path, first, net, status):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    for event in (option("p1", "open", 1, strategy=first, price="2"), option("x1", "close", 4, target="p1", price="3"),
                  option("p2", "open", 4, price="4"), option("x2", "close", 7, target="p2", price="2")):
        writer.upsert_trade_event(event)
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "roll_step_links": [{"open_event_id": "p2", "close_event_id": "x1", "fact_id": "r1", "evidence_refs": ["test"]}]}
    result = report(writer, facts, eval_view="cycle")
    cycle, = result["detail"]["rows"]
    assert cycle["status"] == status
    assert val(result["homepage"][0]["behavior"], "net_pnl") == 100
    assert result["homepage"][0]["behavior"]["lots"] == 2
    income = result["homepage"][0]["earnings"]
    assert val(income, "net_pnl") == net
    if status == "pending":
        assert cycle["closed_cycle_pnl"]["value"] is None
        assert result["homepage"][0]["trade_quality"]["closed_n"] == 0
    else:
        assert val(cycle, "closed_cycle_pnl") == 100


def test_optional_wheel_perspective_neither_credits_again_nor_blocks_ordinary_legs(tmp_path):
    writer, facts = example(tmp_path)
    baseline = report(writer, facts)
    link = {"open_event_id": "put", "branch_id": "B", "delivery_shares_per_contract": 100, "evidence_refs": ["link"]}
    instance = {**SCOPE, "wheel_instance_id": "W", "symbol": "SYNTH", "option_bindings": [link]}
    facts["wheel_metadata"] = [instance]
    linked = report(writer, facts)
    assert linked["perspectives"]["wheel_coverage"]["value"] == 1
    assert val(linked["homepage"][0]["behavior"], "net_pnl") == 154
    assert linked["homepage"] == baseline["homepage"]
    link["open_event_id"] = ["malformed"]
    invalid = report(writer, facts)
    assert invalid["perspectives"]["wheel_coverage"]["value"] is None
    assert invalid["homepage"] == baseline["homepage"]
    instance["account"] = "outside"
    assert report(writer, facts)["perspectives"]["wheel_coverage"]["status"] == "not_applicable"


def test_explicit_wheel_opening_is_one_underlying_csp_even_without_instance_file(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    put = option("put", "open", 1, strategy="wheel", price="1")
    writer.upsert_trade_event(replace(put, raw_payload={**put.raw_payload, "leg_role": "wheel_put",
                                                        "source_wheel_branch_id": "B"}))
    writer.upsert_trade_event(option("exit", "close", 5, target="put", price=".4"))
    data = report(writer, eval_view="trade")
    entry, = data["detail"]["rows"]
    assert entry["strategy"] == "csp" and entry["attribution_sources"] == ["wheel_link"]
    assert val(data["homepage"][0]["earnings"], "net_pnl") == 60


def test_whole_strategy_sharpe_requires_all_bound_same_currency_accounts(tmp_path):
    from test_evaluation_strategy_sharpe import daily_facts

    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    writer.upsert_trade_event(option("put", "open", 10, price="1"))
    writer.upsert_trade_event(option("exit", "close", 11, price=".70", target="put"))
    cutoffs = [START + (day + 2 * (day // 5)) * DAY for day in range(61)]
    period = EvaluationWindow("statement", START, cutoffs[-1])
    series, rates = daily_facts(cutoffs)
    flat, secured = segments()[:2]
    secured["end_exclusive_at_ms"] = START + 11 * DAY
    flat_end = {**flat, "start_at_ms": START + 11 * DAY, "end_exclusive_at_ms": cutoffs[-1]}
    second = {**SCOPE, "account": "sy"}
    facts = {"schema_version": "performance_evaluation_evidence.v1", "strategy_daily_returns": [series],
             "physical_account_bindings": [SCOPE, second, deepcopy(second)], "risk_free_rate_series": rates,
             "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": "put",
                                            "delivery_shares_per_contract": 100}],
             "cross_broker_asset_snapshots": [flat, secured, flat_end]}

    def query(accounts=("lx", "sy")):
        return next(r for r in report(writer, facts, accounts=accounts, period=period)["homepage"] if r["currency"] == "USD")

    single = query(("lx",))
    assert Decimal(single["risk"]["sharpe"]["value"]).quantize(Decimal(".001")) == Decimal(".787")
    combined = query()
    assert combined["risk"]["sharpe"]["value"] is None
    assert "strategy_daily_scope_or_window_unproven" in combined["risk"]["sharpe"]["missing_reasons"]
    assert combined["earnings"] == single["earnings"] and val(combined["earnings"], "net_pnl") == 30
    assert combined["capital_efficiency"] == single["capital_efficiency"]
    assert val(combined["capital_efficiency"], "holding_period_average") == 9500

    # Appending a label to a previously single-account series proves no combined return.
    series["physical_accounts"].append({"account": "sy", "broker": "futu"})
    assert query()["risk"]["sharpe"]["value"] is None
    series["scope_evidence_refs"] = ["verified-strategy-composite"]
    assert query()["risk"]["sharpe"]["value"] == single["risk"]["sharpe"]["value"]
    series["physical_accounts"].pop()
    series.pop("scope_evidence_refs")
    facts["physical_account_bindings"].pop()
    second["currency"] = "HKD"
    assert query()["risk"]["sharpe"]["value"] is not None
    second["currency"] = "USD"
    facts["cross_broker_asset_snapshots"].append({**flat, "account": "sy", "end_exclusive_at_ms": cutoffs[-1]})
    assert query()["risk"]["sharpe"]["value"] is None
    second["strategy_exclusion"] = {"start_at_ms": START, "end_exclusive_at_ms": cutoffs[-1],
        "verified": True, "no_allocated_funds": True, "evidence_refs": ["outside-mandate"]}
    assert query()["risk"]["sharpe"]["value"] is not None
    facts["cross_broker_asset_snapshots"].pop()
    assert query()["risk"]["sharpe"]["value"] is not None
    for key, value in (("no_allocated_funds", False), ("start_at_ms", START + 1), ("evidence_refs", [" "])):
        proof = second["strategy_exclusion"]
        original = proof[key]
        proof[key] = value
        assert query()["risk"]["sharpe"]["value"] is None
        proof[key] = original
    writer.upsert_trade_event(option("other-put", "open", 10, price="1", account="sy"))
    assert query()["risk"]["sharpe"]["value"] is None


@pytest.mark.parametrize("bad_source", [{"fact_id": " "}, {"evidence_refs": [None]}, {"evidence_refs": ["  "]}])
def test_linked_booked_income_requires_a_real_identity_and_source(tmp_path, bad_source):
    writer, facts = example(tmp_path, mixed=True)
    facts["corporate_actions_and_income"].append({**SCOPE, "kind": "interest", "fact_id": "earned",
        "amount_verified": True, "net_amount": "3", "at_ms": START + 25 * DAY, "recognition": "booked",
        "source_open_event_id": "put", "policy_allowed": True, "attribution_verified": True,
        "already_included": False, **bad_source})
    home, = report(writer, facts)["homepage"]
    assert home["earnings"]["net_pnl"]["value"] is None and val(home["earnings"], "verified_subtotal") == 154


@pytest.mark.parametrize("cross_window", [False, True])
def test_conflicting_income_suspends_both_claims_before_filtering_or_deduplication(tmp_path, cross_window):
    writer, facts = example(tmp_path, mixed=True)
    income = facts["corporate_actions_and_income"]
    base = {**SCOPE, "kind": "interest", "fact_id": "earned", "amount_verified": True, "net_amount": "3",
            "at_ms": START + 25 * DAY, "recognition": "booked", "policy_allowed": True,
            "attribution_verified": True, "already_included": False}
    put = {**base, "source_open_event_id": "put"}
    call = {**base, "source_open_event_id": "cc", "at_ms": START - 5 * DAY if cross_window else base["at_ms"]}
    outcomes = []
    for rows in ([put, call, put], [call, put, call]):
        facts["corporate_actions_and_income"] = income + rows
        result = report(writer, facts, eval_view="gaps")
        home, = result["homepage"]
        assert home["earnings"]["net_pnl"]["value"] is None and val(home["earnings"], "verified_subtotal") == 154
        assert {r["open_event_id"] for r in result["detail"]["rows"]} == {"put", "cc"}
        assert len(result["detail"]["rows"]) == 2
        amounts = {row["strategy"]: row["net_pnl"] for row in home["by_strategy"]}
        assert set(amounts) == {"csp", "cc"} and all("non_trade_source_conflict" in v["missing_reasons"] for v in amounts.values())
        outcomes.append(home)
    assert outcomes[0] == outcomes[1]


def test_cycle_detail_uses_each_terminal_date_in_a_cross_period_partial_close(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    for event in (option("p", "open", -5, contracts=2, price="1"),
                  option("earlier", "close", -1, price=".2", target="p"),
                  option("current", "close", 3, price=".4", target="p")):
        writer.upsert_trade_event(event)
    result = report(writer, eval_view="cycle")
    quality = result["homepage"][0]["trade_quality"]
    assert quality["closed_n"] == 1 and quality["pending_n"] == 0
    cycle, = result["detail"]["rows"]
    assert cycle["terminal_event_id"] == "current" and val(cycle, "closed_cycle_pnl") == 60


def test_daily_series_without_trades_is_checked_against_eligible_currency_members(tmp_path):
    from test_evaluation_strategy_sharpe import daily_facts

    writer = SQLiteOptionPositionsRepository(tmp_path / "empty.sqlite3")
    cutoffs = [START + (day + 2 * (day // 5)) * DAY for day in range(61)]
    period = EvaluationWindow("statement", START, cutoffs[-1])
    series, rates = daily_facts(cutoffs)
    second = {**SCOPE, "account": "sy", "currency": "HKD"}
    facts = {"schema_version": "performance_evaluation_evidence.v1", "strategy_daily_returns": [series],
             "physical_account_bindings": [SCOPE, second, second], "risk_free_rate_series": rates}

    def query(accounts=("lx", "sy")):
        home, = report(writer, facts, accounts=accounts, period=period)["homepage"]
        assert home["currency"] == "USD" and home["earnings"]["net_pnl"]["value"] is None
        assert home["capital_efficiency"]["full_period_average"]["value"] is None
        return home["risk"]["sharpe"]

    assert not report(writer, facts, accounts=("sy",), period=period)["homepage"]
    single = query(("lx",))
    assert Decimal(single["value"]).quantize(Decimal(".001")) == Decimal(".787")
    assert query()["value"] == single["value"]
    second["currency"] = "USD"
    gap = query()
    assert gap["value"] is None and "strategy_daily_scope_or_window_unproven" in gap["missing_reasons"]
    assert {a["account"] for a in gap["physical_accounts"]} == {"lx", "sy"}
    second["strategy_exclusion"] = {"start_at_ms": START, "end_exclusive_at_ms": cutoffs[-1],
        "verified": True, "no_allocated_funds": True, "evidence_refs": ["outside-mandate"]}
    assert query()["value"] == single["value"]
    second["strategy_exclusion"]["no_allocated_funds"] = False
    assert query()["value"] is None
    series["physical_accounts"].append({"account": "sy", "broker": "futu"})
    assert query()["value"] is None
    series["scope_evidence_refs"] = ["verified-strategy-composite"]
    assert query()["value"] == single["value"]
    assert not report(writer, facts, accounts=("lx",), period=period)["homepage"]


def test_verified_nonzero_returns_contradict_exclusion_only_for_the_same_physical_window(tmp_path):
    from test_evaluation_strategy_sharpe import daily_facts

    writer = SQLiteOptionPositionsRepository(tmp_path / "no-trades.sqlite3")
    cutoffs = [START + (day + 2 * (day // 5)) * DAY for day in range(61)]
    period = EvaluationWindow("statement", START, cutoffs[-1])
    first, rates = daily_facts(cutoffs)
    second, _ = daily_facts(cutoffs, account="sy")
    for i, row in enumerate(second["observations"]):
        row["daily_return"] = "-0.01" if i % 2 else "0.02"
    exclusion = {"start_at_ms": START, "end_exclusive_at_ms": cutoffs[-1],
        "verified": True, "no_allocated_funds": True, "evidence_refs": ["outside-mandate"]}
    other = {**SCOPE, "account": "sy"}
    facts = {"schema_version": "performance_evaluation_evidence.v1", "strategy_daily_returns": [first, second],
             "physical_account_bindings": [SCOPE, other], "risk_free_rate_series": rates}

    def query(accounts=("lx", "sy"), currency="USD"):
        rows = report(writer, facts, accounts=accounts, period=period)["homepage"]
        home = next(r for r in rows if r["currency"] == currency)
        assert home["earnings"]["net_pnl"]["value"] is None and home["capital_efficiency"]["holding_days"] is None
        return home["risk"]["sharpe"]

    assert Decimal(query(("lx",))["value"]).quantize(Decimal(".001")) == Decimal(".787")
    assert Decimal(query(("sy",))["value"]).quantize(Decimal(".001")) == Decimal("5.142")
    assert query()["value"] is None
    other["strategy_exclusion"] = exclusion
    for _ in range(2):
        ratio = query()
        assert ratio["value"] is None and "strategy_daily_scope_or_window_unproven" in ratio["missing_reasons"]
        assert {m["account"] for m in ratio["physical_accounts"]} == {"lx", "sy"}
        assert query(("lx",))["value"] is not None
        facts["strategy_daily_returns"].reverse()

    # Existence of independent activity does not depend on a computable Sharpe.
    flat_nonzero = deepcopy(second)
    for row in flat_nonzero["observations"]:
        row["daily_return"] = "0.01"
    facts["strategy_daily_returns"] = [first, flat_nonzero]
    assert query()["value"] is None
    facts["risk_free_rate_series"] = []
    assert "strategy_daily_scope_or_window_unproven" in query()["missing_reasons"]
    facts["risk_free_rate_series"] = rates
    variations = [None, {**second, "series_source": "account_twr"}, {**second, "evidence_refs": []},
                  {**second, "start_at_ms": START - DAY}, {**second, "currency": "HKD"},
                  {**second, "physical_accounts": [{"account": "sy", "broker": "longbridge"}]}]
    for variant in variations:
        facts["strategy_daily_returns"] = [first] if variant is None else [first, variant]
        assert Decimal(query()["value"]).quantize(Decimal(".001")) == Decimal(".787")
        facts["strategy_daily_returns"].append(second)
        assert query()["value"] is None
    other.pop("strategy_exclusion")
    other["currency"] = second["currency"] = "HKD"
    facts["strategy_daily_returns"] = [first, second]
    facts["risk_free_rate_series"] = rates + [{**r, "currency": "HKD"} for r in rates]
    assert Decimal(query()["value"]).quantize(Decimal(".001")) == Decimal(".787")
    assert Decimal(query(currency="HKD")["value"]).quantize(Decimal(".001")) == Decimal("5.142")


def test_unrelated_observation_cannot_erase_independent_activity_or_supply_a_sharpe(tmp_path):
    from test_evaluation_strategy_sharpe import daily_facts

    writer = SQLiteOptionPositionsRepository(tmp_path / "empty.sqlite3")
    cutoffs = [START + (d + 2 * (d // 5)) * DAY for d in range(61)]
    window = EvaluationWindow("statement", START, cutoffs[-1])
    first, rates = daily_facts(cutoffs)
    second, _ = daily_facts(cutoffs, account="sy")
    second_binding = {**SCOPE, "account": "sy", "strategy_exclusion": {
        "start_at_ms": START, "end_exclusive_at_ms": cutoffs[-1], "verified": True,
        "no_allocated_funds": True, "evidence_refs": ["outside-mandate"]}}
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [SCOPE, second_binding],
             "strategy_daily_returns": [first, second], "risk_free_rate_series": rates}

    def query(accounts=("lx", "sy")):
        home, = report(writer, facts, accounts=accounts, period=window)["homepage"]
        assert home["earnings"]["net_pnl"]["value"] is None and home["capital_efficiency"]["holding_days"] is None
        return home["risk"]["sharpe"]

    valid = second["observations"]
    invalid = [{"start_at_ms": cutoffs[-1], "end_at_ms": cutoffs[-1] + DAY, "daily_return": "0", "evidence_refs": []},
               {**valid[0], "currency": "HKD"}, {**valid[0], "physical_accounts": [{"account": "unused", "broker": "futu"}]},
               {**valid[0], "series_source": "account_twr"}, {**valid[0], "balance_boundary": "after_events"}]
    for unrelated in invalid:
        second["observations"] = [*valid, unrelated]
        for _ in range(2):
            ratio = query()
            assert ratio["value"] is None and "strategy_daily_scope_or_window_unproven" in ratio["missing_reasons"]
            assert {m["account"] for m in ratio["physical_accounts"]} == {"lx", "sy"}
            assert Decimal(query(("lx",))["value"]).quantize(Decimal(".001")) == Decimal(".787")
            assert "strategy_daily_interval_or_source_invalid" in query(("sy",))["missing_reasons"]
            second["observations"].reverse()
            facts["strategy_daily_returns"].reverse()

    # One independently supported nonzero interval is already counterevidence.
    # It cannot yield a daily ratio, nor can an unsupported duplicate cancel it.
    second["observations"] = [*invalid, {**valid[0], "evidence_refs": []}]
    assert Decimal(query()["value"]).quantize(Decimal(".001")) == Decimal(".787")
    second["observations"].append(valid[0])
    assert query()["value"] is None
    joint = {**first, "physical_accounts": first["physical_accounts"] + second["physical_accounts"],
             "scope_evidence_refs": ["joint-strategy-series"]}
    facts["strategy_daily_returns"].append(joint)
    assert Decimal(query()["value"]).quantize(Decimal(".001")) == Decimal(".787")
    joint["observations"] = [*first["observations"], invalid[0]]
    assert "strategy_daily_interval_or_source_invalid" in query()["missing_reasons"]
