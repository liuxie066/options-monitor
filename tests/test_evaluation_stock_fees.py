"""Scoped broker receipts through the normal evidence parser and SQLite read service."""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json

import pytest

from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
from domain.domain.trade_execution import execution_identity_from_input, normalize_execution_input
from src.application.ledger import api
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_evaluation_inventory_proof import direct_sale, settlement
from test_evaluation_phase1 import DAY, END, SOURCE_KINDS, START, SCOPE, option, report, val


def digest(values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def sale_case(tmp_path, *, count=2, link=True, split=False, native=False, carried=False, unequal=False):
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    ext = "31415926"
    physical = digest(["futu", "REAL", ext])
    common = {**SCOPE, "physical_account_ref": physical, "environment": "REAL"}
    order = "synthetic-order"
    parents, fills = [], []
    for i in range(count):
        op, asg = f"put-{i}", f"assignment-{i}"
        # Even one sale can draw inventory from puts with different bases.
        strike = ("95.1", "94.9")[i] if split else "95"
        n = 2 if unequal and not i else 1
        writer.upsert_trade_event(option(op, "open", -1 if carried and not i else 1+i, price="2", strike=strike,
                                        contracts=n))
        writer.upsert_trade_event(option(asg, "assignment", 12+i, target=op, strike=strike, contracts=n,
                                        settlement={**settlement("buy", 100*n), "price": strike}))
        target = assigned_stock_lot_id_for_event(asg)
        deal = "one" if split else f"sale-{i}"
        fee = ("4.666667", "2.333333")[i] if unequal else str(3+i) if count == 2 else "7"
        proof = ({"basis": "actual", "amount": fee, "source": "deal"} if native else
                 {"basis": "estimated", "amount": "1.23", "source": "estimate"})
        row = direct_sale(25, shares=100*n, stock_event_id=f"direct-{i}", target_stock_lot_id=target, source_deal_id=deal,
                          price="95.50" if split else ("95.40", "95.60")[i], fee_provenance=proof,
                          fees=fee if native else "0")
        if link:
            row.update(order_id=order, futu_account_id=ext)
        if split:
            row["stock_event_id"] = f"parent:allocation:{i+1}"
        parents.append(row)
    if split:
        parent = dict(parents[0], shares=sum(c["shares"] for c in parents), stock_event_id="parent", sale_allocations=parents,
                      fees="7" if native else "0",
                      fee_provenance=dict(parents[0]["fee_provenance"], amount="7" if native else "2.46"))
        parents = [parent]
    for row in parents:
        writer.upsert_assigned_stock_event(row)
        fill = {"deal_ref": digest([physical, "deal", row["source_deal_id"]]),
                "event_ref": digest([physical, "sale", row["stock_event_id"]]),
                "trade_time_ms": row["trade_time_ms"], "shares": row["shares"], "price": row["price"]}
        if split:
            fill["allocations"] = [{"event_ref": digest([physical, "sale", part["stock_event_id"]]),
                                    "lot_ref": digest([physical, "lot", part["target_stock_lot_id"]]),
                                    "shares": part["shares"]} for part in row["sale_allocations"]]
        else:
            fill["lot_ref"] = digest([physical, "lot", row["target_stock_lot_id"]])
        fills.append(fill)
    proof = dict(common, kind="stock_sale_order_fee", symbol="SYNTH", order_ref=digest([physical, "order", order]),
                 side="sell", source="broker_order_receipt", revision=1, status="filled",
                 filled_shares=sum(p["shares"] for p in parents),
                 fee_amount="7", fee_components=[dict(kind="commission", amount="5"), dict(kind="other", amount="2")],
                 fills=fills)
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [common],
             "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": f"put-{i}",
                                            "delivery_shares_per_contract": 100} for i in range(count)],
             "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True,
                "covered_kinds": ["dividend"], "status": "completeness_proven",
                "start_at_ms": START-DAY, "end_exclusive_at_ms": END+DAY}]}
    return writer, facts, proof


def query(writer, facts, *proofs):
    data = deepcopy(facts)
    data["settlement_confirmations"].extend(proofs)
    result = report(writer, data, accounts=("lx",), eval_view="trade")
    return result, result["homepage"][0]["behavior"]


def samples(proof):
    allocations = proof["fills"][0].get("allocations", proof["fills"])
    for i, part in enumerate(allocations):
        part.update(fee_amount=str(3+i), evidence_refs=[f"allocated-{i}"])
    return proof


def expense(name="linked", source="direct-0", amount="7"):
    return {**SCOPE, "kind": "unattributed_fee", "fact_id": name, "source_event_id": source,
            "at_ms": START + 25 * DAY, "amount_verified": True, "amount": amount,
            "recognition": "booked", "source_open_event_id": "put-0", "policy_allowed": True,
            "attribution_verified": True, "already_included": False}


def database(writer):
    with writer._connect() as db:
        return list(db.iterdump())


@pytest.mark.parametrize("split", [False, True])
def test_order_and_allocation_do_not_shift_or_duplicate_money(tmp_path, split):
    writer, facts, proof = sale_case(tmp_path, split=split)
    old = database(writer)
    res0, base = query(writer, facts)
    assert val(base, "known_subtotal") == 400 and base["missing_lots"] == 2
    res, view = query(writer, facts, proof, deepcopy(proof))
    assert view["sources"] == base["sources"] == 6
    assert view["missing_lots"] == 2 and view["estimated_stock_sale_fees"] is None
    assert res["homepage"][0]["trade_quality"] == res0["homepage"][0]["trade_quality"]
    for part in [view, view["by_opening"]["new"], view["by_behavior"][0],
                 view["by_behavior"][0]["by_opening"]["new"]]:
        assert val(part, "known_subtotal") == 493 and part["net_pnl"]["value"] is None
        assert len(part["order_adjustments"]) == 1
        assert Decimal(part["order_adjustments"][0]["increment"]) == 93
    assert val(view["components"]["stock"], "known_subtotal") == 93
    assert all(r["value"]["value"] is None for r in res["detail"]["rows"] if r["source_kind"] == "stock")
    assert "synthetic-order" not in json.dumps(res) and proof["order_ref"] not in json.dumps(res)
    complete = samples(dict(deepcopy(proof), revision=2))
    res, view = query(writer, facts, complete, proof)
    assert "order_adjustments" not in view and view["missing_sources"] == 0
    assert val(view, "net_pnl") == 493
    assert sorted(val(r, "value") for r in res["detail"]["rows"] if r["source_kind"] == "stock") == [37, 56]
    assert query(writer, facts, proof, complete, dict(complete, revision=3, withdrawn=True))[1] == base
    assert database(writer) == old


@pytest.mark.parametrize("link", [False, True])
def test_single_sale_legacy_identity_requires_matching_deal(tmp_path, link):
    writer, facts, proof = sale_case(tmp_path, count=1, link=link)
    res, view = query(writer, facts, proof)
    assert val(view, "net_pnl") == 233 and view["missing_lots"] == 0
    assert val(res["homepage"][0]["earnings"], "verified_subtotal") == 233
    assert res["quality"]["normalization"]["stock_sale_fees"]["applied_fills"] == 1
    other = dict(deepcopy(proof), order_ref="0" * 64)
    proof["fills"][0]["deal_ref"] = "0" * 64
    assert val(query(writer, facts, proof)[1], "known_subtotal") == 200
    if not link:
        duplicate = dict(other, order_ref="1" * 64)
        assert val(query(writer, facts, other, duplicate)[1], "known_subtotal") == 200


@pytest.mark.parametrize("mode", ["order", "allocated", "native"])
@pytest.mark.parametrize("split", [True, False])
def test_linked_expense_charged_once_different_expense_preserved(tmp_path, mode, split):
    writer, facts, proof = sale_case(tmp_path, split=split, native=mode == "native")
    if mode == "allocated":
        samples(proof)
    facts["corporate_actions_and_income"].append(expense(source="parent" if split else "direct-0"))
    for expected in (493, 486):
        res, view = query(writer, facts, proof)
        assert val(view, "known_subtotal") == val(view["by_opening"]["new"], "known_subtotal") == expected
        if mode != "order":
            amounts = res["accounting"]["contributions"]["sources"]
            assert sum(val(r, "value") for r in amounts) == expected
        facts["corporate_actions_and_income"].append(expense("separate", "different-event"))


@pytest.mark.parametrize("problem", [
    "owner", "currency", "sale_time", "quantity", "price", "lot", "same_revision", "bad_sum", "duplicate",
    "order", "incomplete", "fee_amount", "conflict", "terms", "partial_fee", "duplicated_charge", "bad_identity",
])
def test_cannot_manufacture_full_order(tmp_path, problem):
    writer, facts, proof = sale_case(tmp_path)
    inputs = [proof]
    first, second = proof["fills"]
    if problem == "owner":
        proof["physical_account_ref"] = "wrong"
    elif problem == "currency":
        proof["currency"] = "HKD"
    elif problem == "sale_time":
        first["trade_time_ms"] += 1
    elif problem == "quantity":
        second["shares"] -= 1
    elif problem == "price":
        second["price"] = first["price"]
    elif problem == "lot":
        second["lot_ref"] = first["lot_ref"]
    elif problem == "same_revision":
        inputs.append(dict(proof, fee_amount="4"))
    elif problem == "bad_sum":
        proof["fee_components"][0]["amount"] = "3"
    elif problem == "duplicate":
        proof["fills"][1] = first
    elif problem == "order":
        proof["order_ref"] = "0" * 64
    elif problem == "incomplete":
        proof.update(fills=[first], filled_shares=100)
    elif problem == "fee_amount":
        proof["fee_amount"] = "7.004"
    elif problem == "conflict":
        facts["corporate_actions_and_income"].append(expense(amount="8"))
    elif problem == "terms":
        proof["status"] = "partially_filled"
    elif problem == "partial_fee":
        first.update(fee_amount="3", evidence_refs=["partial"])
    elif problem == "duplicated_charge":
        proof["fee_components"][0]["kind"] = "other"
    else:
        facts["physical_account_bindings"].append(dict(facts["physical_account_bindings"][0], account="other"))
    before = query(writer, facts)[1]
    res, view = query(writer, facts, *inputs)
    assert view == before and res["quality"]["normalization"]["stock_sale_fees"]["rejected"]


def test_single_order_cannot_cross_opening_groups(tmp_path):
    writer, facts, proof = sale_case(tmp_path, carried=True)
    before = query(writer, facts)[1]
    result, after = query(writer, facts, proof)
    assert before == after
    assert result["quality"]["normalization"]["stock_sale_fees"]["pending_orders"] == 1


def test_conflicting_allocation_and_expense_links_do_not_cancel_costs(tmp_path):
    writer, facts, proof = sale_case(tmp_path, split=True)
    proof["fills"][0]["fee_amount"] = "8"
    res, home = query(writer, facts, proof)
    assert "order_adjustments" not in home and val(home, "known_subtotal") == 400
    assert res["quality"]["normalization"]["stock_sale_fees"]["rejected"]
    proof["fills"][0]["fee_amount"] = "7"
    facts["corporate_actions_and_income"].append(dict(expense(source="other"), order_ref=proof["order_ref"]))
    assert query(writer, facts, proof)[1] == query(writer, facts)[1]


def test_order_amount_is_visible_through_bounded_local_and_service_queries(tmp_path, monkeypatch):
    from src.application.agent_tools import positions
    from src.application.performance import query_http
    from src.interfaces.cli import option_performance as cli
    from src.interfaces.cli.main import parse_args
    from test_evaluation_archive import runtime
    from test_evaluation_dispatch import call_bot
    from test_evaluation_retention import _collect, _rotate
    from test_performance_query_service import TOKEN, _running

    writer, facts, proof = sale_case(tmp_path)
    config, _ = runtime(tmp_path, monkeypatch)
    # The real runtime supplies the binding. The file contains only supplemental evidence.
    facts.pop("physical_account_bindings")
    assert _collect(tmp_path, monkeypatch, []) == ["ok"]
    _rotate(tmp_path)
    # The regular preparation above initializes its own FX tables in this temporary database.
    # From this point on the complete read-side query must leave that same database unchanged.
    before = database(writer)
    facts["settlement_confirmations"].append(proof)
    evidence = tmp_path / "order.json"
    evidence.write_text(json.dumps(facts))
    payload = {"config_key": "us", "account": "lx", "basis": "evaluation"}

    def verify(*argv):
        args = parse_args(["option-performance", "report", "--basis", "evaluation",
                           "--config-key", "us", "--account", "lx", *argv])
        report = cli.handle_option_performance_command(args)
        assert val(report["homepage"][0]["behavior"], "known_subtotal") == 493
        agent = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0]
        bot, visible = call_bot(payload)
        assert agent["homepage"] == bot["homepage"] == visible["homepage"]
        home = visible["homepage"][0]["behavior"]
        row, = call_bot(dict(payload, eval_view="behavior"))[1]["rows"]
        for part in [home, home["by_opening"]["new"], row, row["components"]["stock"]]:
            item = part["order_adjustment"]
            assert item["orders"] == 1 and Decimal(item["fee"]) == 7 and Decimal(item["increment"]) == 93
            assert part["net_pnl"]["value"] is None and "order_adjustments" not in part
        for private in ["synthetic-order", proof["order_ref"], "fee_components", "commission", "deal_ref"]:
            assert private not in json.dumps([report, agent, visible, row])

    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    verify("--evidence-file", str(evidence))
    monkeypatch.delenv("OM_PERFORMANCE_EVIDENCE_FILE")
    server = query_http.create_performance_query_server(config_key="us", config_path=config,
                                                        token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        verify()
    assert before == database(writer)


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("mode", ["native", "native_only", "allocated"])
def test_one_linked_fee_can_be_a_subset_but_cannot_move_between_allocations(tmp_path, split, mode):
    writer, facts, proof = sale_case(tmp_path, split=split, native=mode != "allocated")
    receipts = [] if mode == "native_only" else [samples(proof)]
    facts["account_equity_observations"] = [dict(SCOPE, at_ms=t, net_equity=str(n), net_equity_verified=True,
        balance_boundary="before_events") for t, n in ((START, 10000), (END, 10493))]
    facts["cash_flow_completeness_proofs"] = [dict(SCOPE, start_at_ms=START, end_exclusive_at_ms=END,
        status="completeness_proven", external_security_transfers="none")]
    facts["corporate_actions_and_income"].append(dict(SCOPE, kind="account_source_coverage",
        status="completeness_proven", complete_for=sorted(SOURCE_KINDS), assets_currency="USD",
        fx_activity="none", start_at_ms=START, end_exclusive_at_ms=END))

    def claim(i, amount):
        source = f"parent:allocation:{i+1}" if split else f"direct-{i}"
        return dict(expense(f"fee-{i}", source, str(amount)), source_open_event_id=f"put-{i}",
                    evidence_refs=[f"allocated-{i}"], order_ref=proof["order_ref"],
                    physical_account_ref=proof["physical_account_ref"])

    income = facts["corporate_actions_and_income"]
    for extra in ([claim(0, 3)], [claim(1, 4)], [claim(1, 4), claim(0, 3)], [claim(0, 3), claim(0, 3)]):
        result, view = query(writer, dict(facts, corporate_actions_and_income=income + extra), *receipts)
        assert val(view, "net_pnl") == val(view["by_opening"]["new"], "net_pnl") == 493
        assert val(result["homepage"][0]["earnings"], "verified_subtotal") == 493
        rec, = result["accounting"]["contributions"]["account_reconciliation"]
        assert val(rec, "source_total") == 493 and val(rec, "residual") == 0
    for wrong in ([claim(0, 4), claim(1, 3)], [claim(0, 3), dict(claim(0, 3), fact_id="repeat")]):
        result, view = query(writer, dict(facts, corporate_actions_and_income=income + wrong), *receipts)
        diagnostic = result["quality"]["normalization"]["stock_sale_fees"]
        assert diagnostic["rejected"] and "existing_expenses_matched" not in diagnostic
        assert view["net_pnl"]["value"] is None
        if mode != "allocated":
            assert val(view, "known_subtotal") == 493


@pytest.mark.parametrize("source", ["parent", "parent:allocation:1"])
@pytest.mark.parametrize("mode", ["native", "native_only", "allocated"])
def test_split_stock_fees_follow_native_six_decimal_precision(tmp_path, source, mode):
    writer, facts, proof = sale_case(tmp_path, split=True, native=mode != "allocated", unequal=True)
    if mode == "allocated":
        for i, child in enumerate(proof["fills"][0]["allocations"]):
            child.update(fee_amount=("4.666667", "2.333333")[i], evidence_refs=[f"split-{i}"])
    facts["corporate_actions_and_income"].append(dict(expense(source=source,
        amount="7" if source == "parent" else "4.666667"), order_ref=proof["order_ref"]))
    res, view = query(writer, facts, *([] if mode == "native_only" else [proof]))
    assert val(view, "net_pnl") == 733
    assert res["quality"]["normalization"]["stock_sale_fees"]["existing_expenses_matched"] == 1


@pytest.mark.parametrize("mode", [
    "same", "foreign", "simulation", "order", "deal", "missing_fill", "wrong_namespace", "wrong_quantity",
    "wrong_price", "wrong_clock", "wrong_symbol",
])
def test_conflicting_execution_or_incomplete_order_cannot_supply_a_fee(tmp_path, mode):
    source, facts, proof = sale_case(tmp_path, count=2 if mode == "missing_fill" else 1, link=False)
    writer = SQLiteOptionPositionsRepository(tmp_path / "history.sqlite3")
    for t in source.list_trade_events():
        writer.upsert_trade_event(t)
    for sale in source.list_assigned_stock_events():
        external = "77777777" if mode == "foreign" else "31415926"
        env = "SIMULATE" if mode == "simulation" else "REAL"
        at = sale["trade_time_ms"] + int(mode == "wrong_clock")
        execution = normalize_execution_input({
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {"broker_account_id": f"futu:{env}:{external}", "broker_id": "futu",
                "external_account_id": external, "environment": env, "account_label": "lx"},
            "instrument_ref": {"asset_type": "stock", "market": "US", "currency": "USD",
                               "symbol": "OTHER" if mode == "wrong_symbol" else "SYNTH"},
            "external_id_namespace": "futu.deal",
            "external_execution_id": "else" if mode == "deal" else sale["source_deal_id"],
            "external_order_namespace": "other.order" if mode == "wrong_namespace" else "futu.order",
            "external_order_id": "other" if mode == "order" else "synthetic-order",
            "side": "sell", "quantity": "101" if mode == "wrong_quantity" else "100",
            "price": "95" if mode == "wrong_price" else sale["price"], "currency": "USD",
            "occurred_at_utc": datetime.fromtimestamp(at / 1000, timezone.utc).isoformat()})
        assert not execution["errors"]
        row = dict(sale, source="broker", futu_account_id="31415926", execution_input=execution,
                   execution_id=execution_identity_from_input(execution))
        assert api.record_assigned_stock_event(writer, sale_event=row)["created"]
    if mode == "missing_fill":
        proof.update(filled_shares=100, fills=proof["fills"][:1])
    res, view = query(writer, facts, proof)
    if mode == "same":
        assert val(view, "net_pnl") == 233
    else:
        assert view == query(writer, facts)[1]
        assert val(view, "known_subtotal") == (400 if mode == "missing_fill" else 200)
        assert res["quality"]["normalization"]["stock_sale_fees"]["rejected"]


@pytest.mark.parametrize("change", [
    {"physical_account_ref": "wrong"}, {"environment": "SIMULATE"}, {"futu_account_id": "other"}, {},
])
def test_expense_identity_checks_and_unselected_malformed_fact(tmp_path, change):
    writer, facts, proof = sale_case(tmp_path, count=1)
    item = dict(expense(), physical_account_ref=proof["physical_account_ref"], order_ref=proof["order_ref"])
    facts["corporate_actions_and_income"].extend([{**item, **change},
        dict(expense(source="other"), account="unselected", fact_id=["bad"])])
    res, view = query(writer, facts, proof)
    if change:
        assert val(view, "known_subtotal") == 193 and view["net_pnl"]["value"] is None
        assert res["quality"]["normalization"]["stock_sale_fees"]["rejected"]
    else:
        assert val(view, "net_pnl") == 233


@pytest.mark.parametrize("split", [False, True])
def test_group_receipt_distinguishes_disjoint_expenses_from_overlapping_claims(tmp_path, split):
    writer, facts, proof = sale_case(tmp_path, split=split)
    first, second = ("parent:allocation:1", "parent:allocation:2") if split else ("direct-0", "direct-1")
    fees = [dict(expense(f"fee-{i}", source, str(3+i)), order_ref=proof["order_ref"],
                 source_open_event_id=f"put-{i}") for i, source in enumerate([first, second])]
    base = facts["corporate_actions_and_income"]
    for rows in (fees, list(reversed(fees))):
        data = dict(facts, corporate_actions_and_income=base+rows)
        result, view = query(writer, data, proof)
        assert val(view, "known_subtotal") == val(view["by_opening"]["new"], "known_subtotal") == 493
        assert view["net_pnl"]["value"] is None and view["missing_lots"] == 2
        adjustment, = view["order_adjustments"]
        assert Decimal(adjustment["previously_charged"]) == 7 and Decimal(adjustment["increment"]) == 100
        assert result["quality"]["normalization"]["stock_sale_fees"]["applied_orders"] == 1

    parent = dict(expense("full", "parent" if split else None, "7"), order_ref=proof["order_ref"])
    data = dict(facts, corporate_actions_and_income=base + [parent, fees[0]])
    for receipt in [proof, samples(deepcopy(proof))]:
        result, view = query(writer, data, receipt)
        assert view["net_pnl"]["value"] is None and val(view, "known_subtotal") == 400
        assert result["quality"]["normalization"]["stock_sale_fees"]["rejected"]
        assert "order_adjustments" not in view


@pytest.mark.parametrize("kind", ["statement", "observation"])
@pytest.mark.parametrize("receipt", [True, False])
def test_late_booking_does_not_charge_prior_native_fills_again(tmp_path, kind, receipt):
    from domain.domain.performance.evaluation_window import EvaluationWindow
    from domain.domain.performance.models import StockInstrumentKey

    seed, facts, proof = sale_case(tmp_path / "seed", native=True)
    writer = SQLiteOptionPositionsRepository(tmp_path / "booked.sqlite3")
    writer.upsert_trade_event(option("put-0", "open", 1, price="2", contracts=2))
    writer.upsert_trade_event(option("assignment-0", "assignment", 12, target="put-0", contracts=2,
                                     settlement=settlement("buy", 200)))
    facts["settlement_confirmations"] = facts["settlement_confirmations"][:1]
    edge = END + int(kind == "observation")
    statements = []
    for i, sale in enumerate(sorted(seed.list_assigned_stock_events(), key=lambda row: row["stock_event_id"])):
        at = edge - 1 + i
        sale.update(source="broker", trade_time_ms=at, target_stock_lot_id=assigned_stock_lot_id_for_event("assignment-0"))
        proof["fills"][i].update(trade_time_ms=at, lot_ref=proof["fills"][0]["lot_ref"])
        assert api.record_assigned_stock_event(writer, sale_event=sale)["created"]
        statements.append(dict(expense(f"fee-{i}", sale["stock_event_id"], str(3+i)), at_ms=edge,
                               physical_account_ref=proof["physical_account_ref"], order_ref=proof["order_ref"]))
    if receipt:
        facts["settlement_confirmations"].append(samples(proof))
    facts["corporate_actions_and_income"][0]["end_exclusive_at_ms"] += 1
    facts["supplemental_valuation_marks"] = [dict(SCOPE, fact_id="mark", effective_at_ms=END,
        instrument_key=StockInstrumentKey("SYNTH", "USD").instrument_key, price_basis="broker_book", price="95.6",
        balance_boundary=EvaluationWindow(kind, START, END).balance_boundary)]
    whole = dict(statements[0], amount="7")
    whole.pop("source_event_id")
    extra = dict(expense("other", "different-event", "7"), at_ms=edge)
    before = database(writer)
    for charges, last in ((statements, -4), ([whole], -4), ([whole, extra], -11)):
        data = dict(facts, corporate_actions_and_income=facts["corporate_actions_and_income"] + charges)
        for left, right, expected in ((START, END, 497), (END, END+DAY, last), (START, END+DAY, 497 + last)):
            result = report(writer, data, accounts=("lx",), period=EvaluationWindow(kind, left, right))
            home, = result["homepage"]
            assert val(home["behavior"], "net_pnl") == val(home["earnings"], "verified_subtotal") == expected
            assert not home["behavior"].get("order_adjustments")
            if receipt and left == END:
                assert result["quality"]["normalization"]["stock_sale_fees"]["rejected"]
    # One fill is still in the future. An order charge cannot be treated as
    # either the known fill's fee or a proven additional cost.
    facts["corporate_actions_and_income"].append(dict(whole, at_ms=edge-1))
    result = report(writer, facts, accounts=("lx",), period=EvaluationWindow(kind, START, END))
    behavior = result["homepage"][0]["behavior"]
    assert val(behavior, "known_subtotal") == 497 and behavior["net_pnl"]["value"] is None
    assert database(writer) == before


@pytest.mark.parametrize("later", ["future", "estimated"])
def test_confirmed_native_fill_survives_incomplete_order_and_adjacent_windows(tmp_path, later):
    from domain.domain.performance.evaluation_window import EvaluationWindow
    from domain.domain.performance.models import StockInstrumentKey

    seed, facts, proof = sale_case(tmp_path / "seed", native=True)
    writer = SQLiteOptionPositionsRepository(tmp_path / "windows.sqlite3")
    for event in seed.list_trade_events():
        writer.upsert_trade_event(event)
    facts["supplemental_valuation_marks"] = [dict(SCOPE, fact_id="end", effective_at_ms=END,
        instrument_key=StockInstrumentKey("SYNTH", "USD").instrument_key, price_basis="broker_book", price="95.6")]
    statements = []
    for i, sale in enumerate(sorted(seed.list_assigned_stock_events(), key=lambda row: row["stock_event_id"])):
        at = END-1000 if not i else END+1000 if later == "future" else END-500
        proof["fills"][i]["trade_time_ms"] = at
        sale.update(source="broker", trade_time_ms=at)
        if i and later == "estimated":
            sale.update(fees="0", fee_provenance=dict(basis="estimated", amount="1.23", source="estimate"))
        else:
            statements.append(dict(expense(f"old-{i}", sale["stock_event_id"], str(3+i)), at_ms=at,
                physical_account_ref=proof["physical_account_ref"], order_ref=proof["order_ref"],
                source_open_event_id=f"put-{i}"))
        assert api.record_assigned_stock_event(writer, sale_event=sale)["created"]
    before = database(writer)
    facts["corporate_actions_and_income"].extend(statements)
    expected = 497 if later == "future" else 437
    for receipts in ([], [proof]):
        # A full-order claim cannot price a partial order, but the proved 3 is still present once.
        result, home = query(writer, facts, *receipts)
        assert val(home, "known_subtotal") == val(home["by_opening"]["new"], "known_subtotal") == expected
        assert val(result["homepage"][0]["earnings"], "verified_subtotal") == expected
        assert "order_adjustments" not in home
        assert (home["net_pnl"]["value"] is None) == (later == "estimated")
        if receipts:
            assert result["quality"]["normalization"]["stock_sale_fees"]["rejected"]
    if later == "future":
        for start, expected in ((END, -4), (START, 493)):
            result = report(writer, facts, accounts=("lx",), period=EvaluationWindow("statement", start, END+DAY))
            assert val(result["homepage"][0]["behavior"], "net_pnl") == expected
    else:
        independent = dict(expense("other", "different", "3"), at_ms=END-1000)
        facts["corporate_actions_and_income"].append(independent)
        assert val(query(writer, facts)[1], "known_subtotal") == 434
    assert database(writer) == before


@pytest.mark.parametrize("allocated", [True, False])
@pytest.mark.parametrize("amount", ["3", "4"])
def test_check_all_owner_overlaps_before_fee_amounts(tmp_path, allocated, amount):
    writer, facts, proof = sale_case(tmp_path, split=True)
    if allocated:
        samples(proof)
    parent = dict(expense("parent", "parent", "7"), order_ref=proof["order_ref"])
    child = dict(expense("child", "parent:allocation:1", amount), order_ref=proof["order_ref"])
    for rows in ([parent, child], [child, parent]):
        data = dict(facts, corporate_actions_and_income=facts["corporate_actions_and_income"] + rows)
        res, view = query(writer, data, proof)
        assert val(view, "known_subtotal") == val(view["by_opening"]["new"], "known_subtotal") == 400
        assert val(res["homepage"][0]["earnings"], "verified_subtotal") == 400
        assert view["net_pnl"]["value"] is None


@pytest.mark.parametrize("mode", ["whole", "allocated", "native", "native_only"])
def test_disputed_expense_only_affects_overlapping_allocation(tmp_path, mode):
    from itertools import permutations

    writer, facts, proof = sale_case(tmp_path, native=mode.startswith("native"))
    if mode == "allocated":
        samples(proof)
    first = dict(expense("first", "direct-0", "3"), order_ref=proof["order_ref"])
    second = dict(expense("second", "direct-1", "4"), order_ref=proof["order_ref"], source_open_event_id="put-1")
    repeat = dict(first, fact_id="repeat")
    for sequence in permutations((first, second, repeat)):
        data = dict(facts, corporate_actions_and_income=facts["corporate_actions_and_income"] + list(sequence))
        res, view = query(writer, data, *([] if mode == "native_only" else [proof]))
        expected = 493 if mode.startswith("native") else 396
        assert val(view, "known_subtotal") == val(view["by_opening"]["new"], "known_subtotal") == expected
        assert val(res["homepage"][0]["earnings"], "verified_subtotal") == expected
        assert view["net_pnl"]["value"] is None
        costs = {r["fact_id"]: r["value"]["value"] for r in res["accounting"]["contributions"]["sources"]
                 if r["source_kind"] == "unattributed_fee"}
        assert costs == {"first": None, "repeat": None, "second": "0" if mode.startswith("native") else "-4"}
