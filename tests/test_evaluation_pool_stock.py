"""Shares enter once, stay locked through delivery, and leave the pool only with proof."""
from dataclasses import replace
from decimal import Decimal

import pytest

from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import OptionInstrumentKey, StockInstrumentKey
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_evaluation_inventory_proof import settlement
from test_evaluation_dynamic_pool import (
    DAY, END, START, PROOF, WINDOW, active, bind, capital, details, mixed, option, pack, point, price, read,
    receipt, statement, transfer, val,
)


def _cc_window(tmp_path, kind, start, end, *, native=False, contracts=1, target="old", **changes):
    writer = SQLiteOptionPositionsRepository(tmp_path / "active.sqlite3")
    period = EvaluationWindow(kind, START + DAY * start, START + DAY * end)
    call = option("call", "open", -6, option_type="call", strike=100, price=2, contracts=contracts)
    at = START + 2 * DAY
    cash = {**settlement("sell"), "price": 100, "event_time_ms": at, "target_stock_lot_id": target, **changes}
    assigned = option("assignment", "assignment", -3, option_type="call", strike=100, target="call", settlement=cash)
    sold = active("sold" if native else "assignment", 2, 100, 100, target="old", symbol="SYNTH")
    for event in (active("old", -10, 200, 80, symbol="SYNTH"), call, assigned, option("put", "open", 4, price=2, symbol="X"),
                  option("p-x", "close", 5, price=1, symbol="X", target="put")):
        writer.upsert_trade_event(event)
    if native:
        writer.upsert_trade_event(sold)
    due = end > 2 or (end == 2 and kind == "observation")
    n = 100 if due else 200
    waiting = contracts - int(due)
    initial = 200 if start == 0 else 100
    points = [point(START+start*DAY, 10000 if start else 0, ("old", "SYNTH", initial, initial)),
              point(START+end*DAY, (10000 if due else 0) + (100 if end > 5 else 0), ("old", "SYNTH", n, n))]
    events = [receipt(sold, 100, 10000, delivery_event_id="assignment")] if due else []
    facts = pack(statement(period, points, events=events, monitors={"SYNTH": True}))
    marks = [price(StockInstrumentKey("SYNTH", "USD"), r["at_ms"], 100, period=period) for r in points]
    if contracts > 1:
        key = OptionInstrumentKey.from_contract_key(call.contract_key, currency="USD", multiplier=100)
        marks.extend(price(key, r["at_ms"], 1, period=period) for r in points)
    facts["supplemental_valuation_marks"] = marks
    locks = [{"open_event_id": "call", "stock_lot_id": "old", "shares": waiting*100}] if waiting else []
    facts["stock_inventory_baselines"] = [{**bind(), "symbol": "SYNTH", "at_ms": points[-1]["at_ms"],
        "balance_boundary": period.balance_boundary, "lots": [{"stock_lot_id": "old", "shares": n}],
        "total_shares": n, "can_sell_qty": n - 100*waiting, "can_sell_excludes_locked": True,
        "locked_deliverable": 100*waiting, "locked_deliverable_verified": True, "cc_allocations": locks}]
    return writer, facts, period


@pytest.mark.parametrize("kind", ["statement", "observation"])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("start", [0, 3])
def test_cc_active_delivery_is_matched_once_including_prior_deliveries(tmp_path, kind, start, native):
    writer, facts, period = _cc_window(tmp_path, kind, start, 8, native=native)
    result = read(writer, facts, period)
    allocation, = details(result, "allocation")
    assert Decimal(allocation["opening_equity"]) == 20000
    assert Decimal(allocation["net_flow"]) == Decimal(allocation["excluded_active_pnl"]) == 0
    assert val(capital(result), "allocated_return") == Decimal(".005")
    holding, = details(result, "shares")
    assert holding["active_shares"] == "100" and val(holding, "unlocked_deliverable_shares") == 100
    assert len(details(result, "movement")) == int(start == 0)
    assert val(result["homepage"][0]["earnings"], "net_pnl") == 100
    assert result["accounting"]["contributions"]["assigned_stock"]["reviews"][0]["status"] == "incomplete_inventory_basis"
    facts["strategy_pool_history"][0]["events"].clear()
    assert capital(read(writer, facts, period))["allocated_return"]["value"] is None


@pytest.mark.parametrize("kind", ["statement", "observation"])
@pytest.mark.parametrize("contracts", [1, 2])
@pytest.mark.parametrize("end", [1, 2])
def test_call_locks_follow_delivery_not_option_expiry(tmp_path, kind, contracts, end):
    writer, facts, period = _cc_window(tmp_path, kind, 0, end, contracts=contracts)
    result = read(writer, facts, period)
    holding, = details(result, "shares")
    delivered = end == 2 and kind == "observation"
    assert val(holding, "locked_shares") == 100 * (contracts - delivered)
    assert val(holding, "unlocked_deliverable_shares") == 100 * (2 - contracts)
    assert val(capital(result), "allocated_return") == 0
    baseline = facts["stock_inventory_baselines"][0]
    baseline.pop("can_sell_excludes_locked")
    incomplete = read(writer, facts, period)
    assert val(capital(incomplete), "allocated_return") == 0
    assert details(incomplete, "shares")[0]["unlocked_deliverable_shares"]["value"] is None
    baseline.update(can_sell_excludes_locked=False, can_sell_qty=baseline["total_shares"])
    assert val(details(read(writer, facts, period), "shares")[0], "unlocked_deliverable_shares") == 100 * (2 - contracts)


def test_mixed_scope_delivery_requires_unique_batch_and_verified_cash(tmp_path):
    writer, facts, period = _cc_window(tmp_path, "observation", 0, 8, target=None)
    failure = read(writer, facts, period)
    assert capital(failure)["allocated_return"]["value"] is None
    assert val(failure["homepage"][0]["earnings"], "net_pnl") == 100


def test_assigned_lot_stays_allocated_on_monitor_exit_during_call(tmp_path):
    writer, facts = mixed(tmp_path)
    history, = facts["strategy_pool_history"]
    at = START + DAY*23
    history["events"] = [{**PROOF, "kind": "monitor", "source_id": "disable", "symbol": "SYNTH",
                          "enabled": False, "at_ms": at, "exits": [{"stock_lot_id": "active", "shares": 4}]}]
    history["balances"].insert(1, point(at, 10000+197+89-9500, ("active", "SYNTH", 10, 10)))
    history["balances"][-1]["active_positions"][0]["pool_shares"] = 6
    issued = option("cc", "open", 21, option_type="call", strike=100, price=".90")
    contract = OptionInstrumentKey.from_contract_key(issued.contract_key, currency="USD", multiplier=100)
    facts["supplemental_valuation_marks"] += [price(StockInstrumentKey("SYNTH", "USD"), at, 92), price(contract, at, ".75")]
    result = read(writer, facts)
    parts = details(result, "segment")
    assert [Decimal(r["strategy_pnl"]) for r in parts] == [197 - 300 + 89 - 75, 200 + 75 - 32]
    assert [Decimal(r["principal"]) for r in parts] == [10740, 786 + 106*92 - 75]
    summary, = details(result, "allocation")
    assert Decimal(summary["strategy_pnl"]) == 154 and Decimal(summary["net_flow"]) == -368
    assert Decimal(summary["excluded_active_pnl"]) == 192
    shares, = details(result, "shares")
    assert not shares["monitor_enabled"] and shares["assigned_shares"] == "100" and shares["allocated_active_shares"] == "6"
    assert Decimal(details(result, "balance")[-1]["assigned_value"]) == 9400
    assert val(capital(result), "full_period_average") == 6300
    del history["balances"][1]
    assert capital(read(writer, facts))["allocated_return"]["value"] is None


@pytest.mark.parametrize("changes", [{"shares": 99}, {"currency": "HKD"}, {"target_stock_lot_id": "wrong"}])
def test_out_of_window_broken_cc_receipt_cannot_reinstate_disputed_inventory(tmp_path, changes):
    writer, facts, period = _cc_window(tmp_path, "statement", 3, 8, **changes)
    raw, = facts["strategy_pool_history"]
    raw["events"].clear()
    for balance in raw["balances"]:
        balance["active_positions"][0].update(shares=200, pool_shares=200)
    answer = read(writer, facts, period)
    assert capital(answer)["allocated_return"]["missing_reasons"] == ["pool_delivery_allocation_unverified"]
    assert val(answer["homepage"][0]["earnings"], "net_pnl") == 100


def test_prior_delivery_duplicated_as_a_stock_sale_needs_a_source_link(tmp_path):
    writer, facts, period = _cc_window(tmp_path, "statement", 3, 8, native=True)
    raw, = facts["strategy_pool_history"]
    raw["events"][0]["source_event_id"] = "assignment"
    for balance in raw["balances"]:
        balance["active_positions"].clear()
    assert capital(read(writer, facts, period))["allocated_return"]["missing_reasons"] == ["pool_delivery_overlap"]


def test_assigned_sale_and_dividend_right_precede_payment_in_same_strategy(tmp_path):
    from test_evaluation_inventory_proof import BATCH, called_away
    writer, facts = called_away(tmp_path, target=BATCH, settlement_time={"event_time_ms": START + DAY*22})
    writer.upsert_trade_event(active("old", -2, 10, 90, symbol="SYNTH"))
    held = ("old", "SYNTH", 10, 10)
    cut = START + 24*DAY
    points = [point(START, 20000, held), {**point(cut, 11500, held), "net_unsettled": 15}, point(END, 12015, held)]
    facts.update(pack(statement(WINDOW, points, events=[transfer(cut, 500)], monitors={"SYNTH": True})))
    facts["supplemental_valuation_marks"] += [price(StockInstrumentKey("SYNTH", "USD"), t, n)
                                                for t, n in ((START, 74), (cut, 98))]
    right = {**bind(), "kind": "dividend_entitlement", "entitlement_id": "right", "stock_lot_id": BATCH,
             "at_ms": START + 17*DAY, "net_amount": 15, "net_amount_verified": True}
    facts["corporate_actions_and_income"] += [
        right, dict(right), {**right, "kind": "dividend_payment", "at_ms": START + 26*DAY}]
    result = read(writer, facts)
    assert val(result["homepage"][0]["earnings"], "net_pnl") == 915
    assert [Decimal(r["principal"]) for r in details(result, "segment")] == [20740, 22795]
    assert [Decimal(r["strategy_pnl"]) for r in details(result, "segment")] == [1315, -400]
    assert [Decimal(r["assigned_value"]) for r in details(result, "balance")] == [0, 9800, 9400]
    summary, = details(result, "allocation")
    assert Decimal(summary["excluded_active_pnl"]) == 200 and Decimal(summary["net_flow"]) == 500
    assert Decimal(summary["strategy_pnl"]) == 915
    points[1]["net_unsettled"] = 0
    assert capital(read(writer, facts))["allocated_return"]["missing_reasons"] == ["pool_equity_bridge_mismatch"]


@pytest.mark.parametrize("contracts", [1, 2])
@pytest.mark.parametrize("gap", ["opening_quote", "cash_total"])
def test_valid_ending_lock_does_not_need_opening_equity(tmp_path, contracts, gap):
    writer, facts, period = _cc_window(tmp_path, "statement", 0, 1, contracts=contracts)
    statement = facts["strategy_pool_history"][0]
    if gap == "opening_quote":
        facts["supplemental_valuation_marks"].pop(0)
    else:
        statement["balances"][0].pop(gap)
    out = read(writer, facts, period)
    assert capital(out)["allocated_return"]["value"] is None
    shares, = details(out, "shares")
    assert val(shares, "locked_shares") == 100 * contracts
    assert val(shares, "unlocked_deliverable_shares") == 100 * (2 - contracts)
    statement["balances"][-1]["active_positions"][0].update(shares=199)
    assert not details(read(writer, facts, period), "shares")


@pytest.mark.parametrize("field", ["cc_allocations", "lots", "contract_terms"])
def test_unreadable_position_evidence_only_affects_deliverability(tmp_path, field):
    writer, facts, period = _cc_window(tmp_path, "statement", 0, 1)
    facts["stock_inventory_baselines"][0][field] = [None]
    out = read(writer, facts, period)
    assert val(capital(out), "allocated_return") == 0
    shares, = details(out, "shares")
    assert shares["active_shares"] == "200"
    assert shares["locked_shares"]["missing_reasons"] == ["pool_coverage_evidence_invalid"]


@pytest.mark.parametrize("mode", ["same", "different", "simulate", "mismatched_id", "wrong_quantity", "nested_only"])
def test_native_assigned_sale_uses_the_bound_physical_source(tmp_path, mode):
    from datetime import datetime, timezone
    from domain.domain.trade_execution import execution_identity_from_input, normalize_execution_input
    from src.application.ledger import api
    from test_evaluation_stock_fees import sale_case
    source, facts, proof = sale_case(tmp_path, count=1, native=True, link=False)
    writer = SQLiteOptionPositionsRepository(tmp_path / "stock.sqlite3")
    for event in source.list_trade_events():
        writer.upsert_trade_event(event)
    sale, = source.list_assigned_stock_events()
    env = "SIMULATE" if mode == "simulate" else "REAL"
    external = "77777777" if mode in ("different", "nested_only") else "31415926"
    execution = normalize_execution_input({
        "schema_version": "trade_execution.v1",
        "broker_account_ref": {"broker_account_id": f"futu:{env}:{external}", "broker_id": "futu",
            "external_account_id": external, "environment": env, "account_label": "lx"},
        "instrument_ref": {"asset_type": "stock", "market": "US", "currency": "USD", "symbol": "SYNTH"},
        "external_id_namespace": "futu.deal", "external_execution_id": sale["source_deal_id"],
        "external_order_namespace": "futu.order", "external_order_id": "synthetic-order",
        "side": "sell", "quantity": "101" if mode == "wrong_quantity" else "100", "price": sale["price"], "currency": "USD",
        "occurred_at_utc": datetime.fromtimestamp(sale["trade_time_ms"]/1000, timezone.utc).isoformat()})
    assert not execution["errors"]
    sale.update(source="broker", futu_account_id="31415926" if mode == "nested_only" else external,
                execution_input=execution, execution_id=execution_identity_from_input(execution))
    if mode == "mismatched_id":
        sale["execution_id"] = "wrong"
        with pytest.raises(ValueError, match="trade_execution_identity_metadata_mismatch"):
            writer.upsert_assigned_stock_event(sale)
        return
    assert api.record_assigned_stock_event(writer, sale_event=sale)["created"]
    raw = statement(WINDOW, [point(START, 10000), point(END, 10233)])
    raw["physical_account_ref"] = proof["physical_account_ref"]
    out = read(writer, dict(facts, strategy_pool_history=[raw]))
    assert val(out["homepage"][0]["earnings"], "net_pnl") == 233
    if mode == "same":
        assert val(capital(out), "allocated_return") == Decimal(".0233")
    else:
        assert capital(out)["allocated_return"]["missing_reasons"] == ["pool_physical_account_unverified"]


@pytest.mark.parametrize("case", ["clean", "parent", "second", "fee", "parent_fee"])
def test_allocated_stock_sale_checks_the_parent_and_its_allocations(tmp_path, case):
    from test_evaluation_stock_fees import sale_case
    source, facts, proof = sale_case(tmp_path, split=True, native=True)
    writer = SQLiteOptionPositionsRepository(tmp_path / "split.sqlite3")
    for event in source.list_trade_events():
        writer.upsert_trade_event(event)
    row, = source.list_assigned_stock_events()
    if case == "parent":
        row.update(physical_account_ref="different")
    if case == "second":
        row["sale_allocations"][1].update(environment="SIMULATE")
    if case in ("fee", "parent_fee"):
        source_row = row if case == "parent_fee" else row["sale_allocations"][1]
        source_row["fee_provenance"].update(physical_account_ref="different")
    writer.upsert_assigned_stock_event(row)
    raw = statement(WINDOW, [point(START, 10000), point(END, 10493)])
    raw["physical_account_ref"] = proof["physical_account_ref"]
    out = read(writer, dict(facts, strategy_pool_history=[raw]))
    assert val(out["homepage"][0]["earnings"], "net_pnl") == 493
    if case == "clean":
        assert val(capital(out), "allocated_return") == Decimal(".0493")
    else:
        assert capital(out)["allocated_return"]["missing_reasons"] == ["pool_history_scope_mismatch"]


@pytest.mark.parametrize("source", ["right", "expense", "coverage"])
@pytest.mark.parametrize("mismatch", [{"environment": "SIMULATE"}, {"physical_account_ref": "different"},
                                      {"broker_account_ref": {"external_account_id": "other"}}])
def test_only_contributing_income_can_invalidate_the_allocated_scope(tmp_path, source, mismatch):
    from test_evaluation_inventory_proof import entitlement
    writer, data = mixed(tmp_path)
    income = data["corporate_actions_and_income"]
    item = income[0]
    delta = 0
    if source == "right":
        delta = 23
        item = entitlement(27)
        income.append(item)
    if source == "expense":
        delta = -54
        item = {**bind(), "kind": "unattributed_fee", "fact_id": "fee", "amount_verified": True, "amount": "54",
                "at_ms": START+25*DAY, "recognition": "booked", "source_open_event_id": "put", "policy_allowed": True,
                "attribution_verified": True, "already_included": False}
        income.append(item)
    data["strategy_pool_history"][0]["balances"][-1]["cash_total"] = str(754 + delta)
    income.extend([dict(entitlement(35), entitlement_id="future", **mismatch),
                   dict(income[0], end_exclusive_at_ms=START, **mismatch)])
    answer = read(writer, data)
    assert val(capital(answer), "allocated_return") == Decimal(154 + delta) / 10740
    item.update(mismatch)
    invalid = read(writer, data)
    assert val(invalid["homepage"][0]["earnings"], "net_pnl") == 154 + delta
    assert capital(invalid)["allocated_return"]["value"] is None
    assert not details(invalid, "day")


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("kind", ["statement", "observation"])
def test_prior_cc_delivery_with_cash_following_both_cuts(tmp_path, native, kind):
    writer, facts, period = _cc_window(tmp_path, kind, 3, 6, native=native)
    raw, = facts["strategy_pool_history"]
    raw["events"][0]["cash_at_ms"] = START + 7*DAY
    for row in raw["balances"]:
        row.update(cash_total=str(int(row["cash_total"])-10000), net_unsettled=10000)
    result = read(writer, facts, period)
    assert val(capital(result), "allocated_return") == Decimal(".005")
    segment, = details(result, "segment")
    assert Decimal(segment["principal"]) == 20000 and Decimal(segment["strategy_pnl"]) == 100
    assert not details(result, "movement")
    assert details(result, "shares")[0]["active_shares"] == "100"
    for row in raw["balances"]:
        row["net_unsettled"] = 0
    gap = read(writer, facts, period)
    assert capital(gap)["allocated_return"]["missing_reasons"] == ["pool_equity_bridge_mismatch"]
    assert val(gap["homepage"][0]["earnings"], "net_pnl") == 100
    raw["events"].clear()
    assert capital(read(writer, facts, period))["allocated_return"]["missing_reasons"] == [
        "pool_delivery_allocation_unverified"]


@pytest.mark.parametrize("other", ["aaa", "zzz"])
@pytest.mark.parametrize("kind", ["statement", "observation"])
def test_other_account_gaps_never_hide_verified_locks(tmp_path, other, kind):
    writer, facts, period = _cc_window(tmp_path, kind, 0, 1)
    opened = option("a", "open", -1, account=other, price=2, symbol="A")
    closed = option("b", "close", 0, account=other, target="a", price=1, symbol="A")
    for event in (opened, closed):
        writer.upsert_trade_event(replace(event, event_time_ms=event.event_time_ms+500))
    key = OptionInstrumentKey.from_contract_key(opened.contract_key, currency="USD", multiplier=100)
    facts["supplemental_valuation_marks"].append(dict(price(key, START, 2, period=period), account=other))
    facts["physical_account_bindings"].append(bind(account=other))
    fee = {**bind(account=other), "kind": "unattributed_fee", "fact_id": "fee", "amount_verified": True,
           "amount": "20", "at_ms": START+1000, "recognition": "booked", "source_open_event_id": "a",
           "policy_allowed": True, "attribution_verified": True, "already_included": False}
    facts["corporate_actions_and_income"] = [fee]
    second = statement(period, [point(START, 10200), point(START+DAY, 10080)], account=other)
    facts["strategy_pool_history"].append(second)
    for issue in (None, "pool_history_scope_mismatch", "book_mark_at_cutoff_missing", "pool_balance_at_cutoff_missing"):
        fee["environment"] = "SIMULATE" if issue == "pool_history_scope_mismatch" else "REAL"
        if issue == "book_mark_at_cutoff_missing":
            facts["supplemental_valuation_marks"].pop()
        if issue == "pool_balance_at_cutoff_missing":
            second["balances"].pop(0)
        answer = read(writer, facts, period, accounts=("lx", other))
        if issue:
            assert capital(answer)["allocated_return"]["missing_reasons"] == [issue]
        else:
            assert val(capital(answer), "allocated_return") == Decimal(80) / 30000
        holding, = details(answer, "shares")
        assert holding["account"] == "lx" and holding["active_shares"] == "200"
        assert val(holding, "locked_shares") == val(holding, "unlocked_deliverable_shares") == 100
