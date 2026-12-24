"""Economic branch quality through the read-only service and synthetic SQLite ledgers."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json

import pytest

from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import OptionInstrumentKey
from domain.domain.trade_execution import EXECUTION_INPUT_VERSION, execution_identity_from_input, normalize_execution_input
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_evaluation_attribution_evidence import V1
from test_evaluation_inventory_proof import settlement
from test_evaluation_phase1 import BATCH, DAY, END, SCOPE, START, WINDOW, example, option, report, val


def mark(event, price, end=END):
    key = OptionInstrumentKey.from_contract_key(event.contract_key, currency=event.currency, multiplier=event.multiplier)
    return {**SCOPE, "currency": event.currency, "fact_id": "mark-" + event.event_id, "price_basis": "broker_book",
            "instrument_key": key.instrument_key, "effective_at_ms": end, "price": str(price)}


def population(writer, closed, held, currency="USD", end=END):
    marks = []
    for i, outcome in enumerate((*closed, *held)):
        identity = currency + str(i)
        attrs = {"symbol": "S" + str(i), "currency": currency, "option_type": "call" if i % 2 else "put"}
        opened = option(identity, "open", 1, price="2", **attrs)
        writer.upsert_trade_event(opened)
        if i < len(closed):
            writer.upsert_trade_event(option(identity + "-terminal", "close", 2, target=identity, price=2-outcome, **attrs))
        elif outcome is not None:
            marks.append(mark(opened, 2-outcome, end))
    return marks


def read(writer, facts, period=WINDOW, **kwargs):
    return report(writer, facts, accounts=("lx",), period=period, eval_view="cycle", **kwargs)


def quality(result):
    home, = result["homepage"]
    return home["trade_quality"]


def rates(result, closed, current, pp):
    q = quality(result)
    for key, (wins, count) in (("completed_win_rate", closed), ("current_profit_share", current)):
        ratio = q[key]
        assert (ratio["numerator"], ratio["denominator"]) == (wins, count)
        if count:
            assert Decimal(ratio["value"]) == Decimal(wins) / count
        else:
            assert ratio["value"] is None
    if pp is None:
        assert q["open_impact_pp"]["value"] is None
    else:
        assert format(val(q, "open_impact_pp"), ".2f") == pp
    return q


@pytest.mark.parametrize(("closed", "held", "a", "b", "pp"), [
    ([1]*6 + [-1], [-1]*3, (6, 7), (6, 10), "-25.71"),
    ([1, -1, 0], [1]*3, (1, 3), (4, 6), "33.33"),
    ([1, 0], [1, 0], (1, 2), (2, 4), "0.00"),
    ([], [1, 0, -1], (0, 0), (1, 3), None),
    ([], [None], (0, 0), (0, 0), None),
    ([-1], [], (0, 1), (0, 1), "0.00"),
    ([1], [None, None], (1, 1), (1, 1), "0.00"),
    ([1], [0, None, -1], (1, 1), (1, 3), "-66.67"),
])
def test_two_rates_are_on_the_same_verified_branches(tmp_path, closed, held, a, b, pp):
    writer = SQLiteOptionPositionsRepository(tmp_path / "votes.sqlite3")
    marks = population(writer, closed, held)
    result = read(writer, {**V1, "supplemental_valuation_marks": marks})
    q = rates(result, a, b, pp)
    assert q["closed_n"] == len(closed) and q["open_n"] == len(held)
    assert q["breakeven_n"] == closed.count(0)
    assert (q["open_wins"], q["open_losses"], q["open_breakeven_n"], q["open_pending_n"]) == (
        held.count(1), held.count(-1), held.count(0), held.count(None))
    assert q["sample_only"] == (None in held)
    if pp is not None:
        assert q["open_impact_pp"]["status"] == ("partial_warning" if None in held else "observed")
    assert result["detail"]["count"] == len(closed) + len(held)
    assert sum(r["status"] == "open" and r["current_cycle_pnl"]["value"] is None
               for r in result["detail"]["rows"]) == held.count(None)


def fill(event, order, *, physical="1001"):
    from domain.domain.symbol_identity import symbol_market

    key = event.contract_key
    execution = normalize_execution_input({"schema_version": EXECUTION_INPUT_VERSION,
        "broker_account_ref": {"broker_account_id": "synthetic", "broker_id": "futu", "external_account_id": physical,
                               "account_label": key.account, "environment": "REAL"},
        "instrument_ref": {"asset_type": "option", "symbol": key.underlying_symbol, "option_type": key.option_type,
            "market": symbol_market(key.underlying_symbol), "strike": str(key.strike), "expiration_ymd": key.expiration_ymd,
            "currency": event.currency, "multiplier": event.multiplier},
        "external_id_namespace": "futu.deal", "external_execution_id": "private-" + event.event_id,
        "external_order_namespace": "futu.order", "external_order_id": order, "side": event.side,
        "quantity": event.contracts, "price": str(event.price), "position_effect": event.event_type,
        "occurred_at_utc": datetime.fromtimestamp(event.event_time_ms/1000, timezone.utc).isoformat(),
        "currency": event.currency})
    assert not execution["errors"]
    return replace(event, raw_payload={**event.raw_payload, "execution_input": execution,
                                       "execution_id": execution_identity_from_input(execution)})


@pytest.mark.parametrize(("same", "split"), [(False, False), (True, False), (True, True), (False, True)])
def test_filled_orders_are_one_vote_only_with_matching_open_and_close_sources(tmp_path, same, split):
    writer = SQLiteOptionPositionsRepository(tmp_path / "exits.sqlite3")
    first = option("base", "open", -4, contracts=1 if split else 2, price=2)
    writer.upsert_trade_event(fill(first, "private-open"))
    if split:
        writer.upsert_trade_event(fill(option("second", "open", -3, price=2), "private-open"))
    for i, day, price in [(1, -1, "1"), (2, 1, "2.50")]:
        event = option(f"exit-{i}", "close", day, target="second" if split and i == 2 else "base", price=price)
        writer.upsert_trade_event(fill(event, "private-exit" if same else f"private-exit-{i}"))
    whole = read(writer, V1, EvaluationWindow("statement", START-5*DAY, END))
    current = read(writer, V1)
    assert "private-" not in json.dumps(whole)
    assert sum(len(g["samples"]) for g in whole["analysis"]["trade_quality"]["sample_groups"]) == 2
    if same:
        for data in (whole, current):
            rates(data, (1, 1), (1, 1), "0.00")
            cycle, = data["detail"]["rows"]
            assert val(cycle, "closed_cycle_pnl") == 50
            assert cycle["completed_at_ms"] == START + DAY
            assert len(cycle["allocation_ids"]) == 2
    else:
        rates(whole, (1, 2), (1, 2), "0.00")
        assert sorted(val(r, "closed_cycle_pnl") for r in whole["detail"]["rows"]) == [-50, 100]
        rates(current, (0, 1), (0, 1), "0.00")


def test_partial_close_does_not_give_the_open_remainder_the_realized_profit(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "split.sqlite3")
    opened = option("base", "open", -5, contracts=3, price=2, fee="1")
    writer.upsert_trade_event(opened)
    writer.upsert_trade_event(option("exit", "close", 1, contracts=2, target="base", price="1"))
    data = read(writer, {**V1, "supplemental_valuation_marks": [mark(opened, 2)]})
    rates(data, (1, 1), (1, 2), "-50.00")
    rows = {r["status"]: r for r in data["detail"]["rows"]}
    assert val(rows["open"], "current_cycle_pnl") == Decimal("-.333333")
    assert val(rows["completed"], "closed_cycle_pnl") + val(rows["open"], "current_cycle_pnl") == 199
    assert data["homepage"][0]["behavior"]["net_pnl"]["value"] is None  # missing opening book only


def link(close, new, **extra):
    return {"fact_id": "roll-" + close, "close_event_id": close, "open_event_id": new,
            "evidence_refs": ["synthetic-roll"], **extra}


@pytest.mark.parametrize("proof", [False, True])
def test_delivery_equivalence_applies_even_to_an_earlier_roll(tmp_path, proof):
    writer = SQLiteOptionPositionsRepository(tmp_path / "scale.sqlite3")
    for r in (option("prior", "open", -4, price=1), option("close", "close", -3, price=3, target="prior"),
              replace(option("later", "open", -2, price=2, strike=90), multiplier=50),
              replace(option("last", "close", 4, price=1, strike=90, target="later"), multiplier=50)):
        writer.upsert_trade_event(r)
    facts = {**V1, "roll_step_links": [link("close", "later", delivery_equivalence_verified=proof)]}
    for start in (START, START - 5*DAY):
        result = read(writer, facts, EvaluationWindow("statement", start, END))
        rates(result, (0, int(proof)), (0, int(proof)), "0.00" if proof else None)
        cycle, = result["detail"]["rows"]
        assert cycle["status"] == ("completed" if proof else "pending")
        if proof:
            assert val(cycle, "closed_cycle_pnl") == -150


def test_multi_roll_and_partial_close_conserve_loss_before_window(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "roll.sqlite3")
    last = option("c", "open", 2, price=2, contracts=3, strike=85)
    for event in (option("a", "open", -7, price=2, contracts=3, fee="1"),
                  option("a-x", "close", -4, target="a", price=3, contracts=3),
                  option("b", "open", -3, price=2, contracts=3, strike=90),
                  option("b-x", "close", 1, target="b", price=2, contracts=3, strike=90), last,
                  option("c-x", "close", 3, target="c", price=".50", contracts=1, strike=85)):
        writer.upsert_trade_event(event)
    links = [link("a-x", "b"), link("b-x", "c")]
    facts = {**V1, "roll_step_links": links + links, "supplemental_valuation_marks": [mark(last, 1)]}
    data = read(writer, facts)
    rates(data, (1, 1), (1, 2), "-50.00")
    rows = {r["status"]: r for r in data["detail"]["rows"]}
    assert val(rows["open"], "current_cycle_pnl") == Decimal("-.666667")
    assert val(rows["completed"], "closed_cycle_pnl") + val(rows["open"], "current_cycle_pnl") == 49


def test_delayed_call_assignment_counted_once_on_delivery(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "delayed.sqlite3")
    at = START + 2*DAY
    for e in (option("put", "open", -7, price=1),
              option("assignment", "assignment", -6, target="put", settlement=settlement("buy")),
              option("cc", "open", -5, option_type="call", strike=100, price=2),
              option("called", "assignment", -3, option_type="call", strike=100, target="cc",
                     settlement={**settlement("sell", 100, BATCH), "event_time_ms": at})):
        writer.upsert_trade_event(e)
    facts = {**V1, "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True,
        "covered_kinds": ["dividend"], "status": "completeness_proven", "start_at_ms": START-10*DAY,
        "end_exclusive_at_ms": END+DAY}]}
    before = START - 10*DAY
    for period in (EvaluationWindow("statement", before, START), EvaluationWindow("statement", before, at)):
        data = read(writer, facts, period)
        assert quality(data)["pending_n"] == 1 and quality(data)["closed_n"] == 0
    for period in (EvaluationWindow("statement", START, END), EvaluationWindow("statement", before, END),
                   EvaluationWindow("observation", START, at), EvaluationWindow("statement", at, END)):
        data = read(writer, facts, period)
        rates(data, (2, 2), (2, 2), "0.00")
        assert {r["strategy"]: val(r, "closed_cycle_pnl") for r in data["detail"]["rows"]} == {"csp": 600, "cc": 200}
        assert {r["completed_at_ms"] for r in data["detail"]["rows"]} == {at}
    assert not read(writer, facts, EvaluationWindow("observation", at, END))["detail"]["rows"]


def test_assigned_stock_and_income_stay_in_the_unfinished_put(tmp_path):
    writer, facts = example(tmp_path, mixed=True, extra=True)
    data = read(writer, facts)
    q = rates(data, (2, 2), (3, 3), "0.00")
    assert q["pending_attribution_lots"] == 0 and not q["sample_only"] and q["open_wins"] == 1
    put = next(r for r in data["detail"]["rows"] if r["strategy"] == "csp" and r["status"] == "open")
    assert val(put, "current_cycle_pnl") == 97 and put["closed_cycle_pnl"]["value"] is None
    facts["corporate_actions_and_income"] = []
    gap = rates(read(writer, facts), (2, 2), (2, 2), "0.00")
    assert gap["open_pending_n"] == 1 and gap["open_wins"] == 0


def linked_income(open_id, amount, day, **kwargs):
    return {**SCOPE, "source_open_event_id": open_id, "kind": "other_net_income", "recognition": "booked",
            "at_ms": START + day*DAY, "policy_allowed": True, "attribution_verified": True, "amount_verified": True,
            "already_included": False, "net_amount": str(amount), "fact_id": "ledger-extra", **kwargs}


@pytest.mark.parametrize("rolled", [True, False])
def test_prior_booked_income_is_allocated_once_across_the_lifetime(tmp_path, rolled):
    writer = SQLiteOptionPositionsRepository(tmp_path / "income.sqlite3")
    writer.upsert_trade_event(option("a", "open", -7, price=2))
    facts = dict(V1)
    if rolled:
        writer.upsert_trade_event(option("a-exit", "close", -4, target="a", price=2))
        writer.upsert_trade_event(option("new", "open", -3, strike=94, price=2))
        facts["roll_step_links"] = [link("a-exit", "new")]
    writer.upsert_trade_event(option("last", "close", 4, target="new" if rolled else "a",
                                     strike=94 if rolled else 95, price="2.50"))
    extra = linked_income("a", 60, -5)
    facts["corporate_actions_and_income"] = [extra, extra, linked_income("a", -200, 6, fact_id="later"),
        linked_income("a", -80, -6, fact_id="included", already_included=True),
        linked_income("a", -150, 4, fact_id="outside", policy_allowed=False)]
    data = read(writer, facts)
    rates(data, (1, 1), (1, 1), "0.00")
    assert val(data["detail"]["rows"][0], "closed_cycle_pnl") == 10
    assert all(source["fact_id"] != extra["fact_id"] for source in data["accounting"]["contributions"]["sources"])
    facts["corporate_actions_and_income"].append({**extra, "net_amount": "15"})
    assert quality(read(writer, facts))["pending_n"] == 1


def test_independent_exits_cannot_share_the_same_unsplit_income(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "claims.sqlite3")
    writer.upsert_trade_event(option("p", "open", 1, price=2, contracts=2))
    writer.upsert_trade_event(option("exit", "close", 3, target="p", price=1))
    writer.upsert_trade_event(option("exit-2", "close", 4, target="p", price=3))
    writer.upsert_trade_event(option("other", "open", 1, price=2, symbol="OTHER"))
    writer.upsert_trade_event(option("other-x", "close", 4, target="other", price=1, symbol="OTHER"))
    facts = {**V1, "corporate_actions_and_income": [linked_income("p", 250, 2)]}
    data = read(writer, facts)
    assert rates(data, (1, 1), (1, 1), "0.00")["pending_n"] == 2
    assert val(data["homepage"][0]["behavior"], "net_pnl") == 350
    assert sorted(row["status"] for row in data["detail"]["rows"]) == ["completed", "pending", "pending"]


def test_stock_partial_disposals_dividend_and_fees_are_one_branch(tmp_path):
    from test_evaluation_inventory_proof import direct_sale, entitlement
    writer, facts = example(tmp_path, mixed=True)
    facts["corporate_actions_and_income"].extend([entitlement(22), entitlement(22)])
    sale = direct_sale(day=23, shares=50, price="85", target_stock_lot_id=BATCH, fees="1",
                       fee_provenance={"basis": "actual", "amount": "1", "source": "synthetic"})
    writer.upsert_assigned_stock_event(sale)
    data = read(writer, facts)
    rates(data, (1, 1), (1, 2), "-50.00")
    by_owner = {row["strategy"]: row for row in data["detail"]["rows"]}
    assert val(by_owner["csp"], "current_cycle_pnl") == 197 - 500 - 1 - 50 + 23
    assert val(by_owner["cc"], "closed_cycle_pnl") == 57
    writer.upsert_assigned_stock_event({**sale, "stock_event_id": "second", "price": "101", "trade_time_ms": START + 26*DAY})
    data = read(writer, facts)
    rates(data, (2, 2), (2, 2), "0.00")
    assert sorted(val(row, "closed_cycle_pnl") for row in data["detail"]["rows"]) == [18, 57]
    assert val(data["homepage"][0]["behavior"], "net_pnl") == 75


def test_split_open_orders_with_remainder_and_unrelated_account(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "open.sqlite3")
    first = fill(option("part-1", "open", 1, price="1"), "same-open")
    for event in (first, fill(option("part-2", "open", 2, price="3"), "same-open"),
                  option("outside", "open", 3, account="sy", price="4")):
        writer.upsert_trade_event(event)
    data = read(writer, {**V1, "supplemental_valuation_marks": [mark(first, "2")]})
    q = rates(data, (0, 0), (0, 1), None)
    assert q["open_breakeven_n"] == q["open_n"] == 1
    cycle, = data["detail"]["rows"]
    assert val(cycle, "current_cycle_pnl") == 0 and cycle["contracts"] == 2


def test_missing_exit_fee_only_suspends_its_own_allocation(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "fees.sqlite3")
    base = option("base", "open", 1, contracts=2, price=2)
    exit_event = option("exit", "close", 2, target="base", price=3)
    writer.upsert_trade_event(base)
    writer.upsert_trade_event(replace(exit_event, raw_payload={**exit_event.raw_payload, "fee_provenance": {
        "basis": "missing", "source": "synthetic", "reason": "not reported"}}))
    data = read(writer, {**V1, "supplemental_valuation_marks": [mark(base, 1)]})
    q = rates(data, (0, 0), (1, 1), None)
    assert q["pending_n"] == 1 and q["open_wins"] == 1 and q["open_pending_n"] == 0


@pytest.mark.parametrize("kind", ["statement", "observation"])
def test_window_does_not_charge_an_earlier_sale_again_on_the_final_branch(tmp_path, kind):
    from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
    from test_evaluation_stock_fees import api, expense, sale_case

    seed, facts, proof = sale_case(tmp_path / "seed", native=True)
    writer = SQLiteOptionPositionsRepository(tmp_path / "charge.sqlite3")
    writer.upsert_trade_event(option("put-0", "open", 1, price="2", contracts=2))
    writer.upsert_trade_event(option("assignment-0", "assignment", 12, target="put-0", contracts=2,
                                     settlement=settlement("buy", 200)))
    facts["settlement_confirmations"] = facts["settlement_confirmations"][:1]
    facts["corporate_actions_and_income"][0]["end_exclusive_at_ms"] += DAY
    edge = END + int(kind == "observation")
    for i, sale in enumerate(sorted(seed.list_assigned_stock_events(), key=lambda row: row["stock_event_id"])):
        sale.update(source="broker", trade_time_ms=edge-1+i, target_stock_lot_id=assigned_stock_lot_id_for_event("assignment-0"))
        assert api.record_assigned_stock_event(writer, sale_event=sale)["created"]
    legacy = dict(expense("fee", "direct-0", "3"), at_ms=edge-1,
                  physical_account_ref=proof["physical_account_ref"], order_ref=proof["order_ref"])
    extra = dict(expense("separate", "other-source", "7"), at_ms=edge-1)
    for charges, expected in (([legacy, legacy], 493), ([dict(legacy, amount="4")], None), ([legacy, extra], 486)):
        data = dict(facts, corporate_actions_and_income=facts["corporate_actions_and_income"] + charges)
        for start in (START, END):
            result = read(writer, data, EvaluationWindow(kind, start, END+DAY))
            cycle, = result["detail"]["rows"]
            if expected is None:
                assert cycle["status"] == "pending" and cycle["closed_cycle_pnl"]["value"] is None
            else:
                assert val(cycle, "closed_cycle_pnl") == expected
            if start == END:
                assert all(r["fact_id"] not in {"fee", "separate"}
                           for r in result["accounting"]["contributions"]["sources"])


@pytest.mark.parametrize("conflict", [None, "roll_close", "final", "missing_order"])
def test_one_roll_order_has_distinct_effects_but_one_owner_throughout(tmp_path, conflict):
    writer = SQLiteOptionPositionsRepository(tmp_path / "roll-owner.sqlite3")
    prior = fill(option("root", "open", 1, price=2), "entry")
    exit_event = fill(option("close", "close", 2, price=1, target="root"), "roll",
                      physical="2002" if conflict == "roll_close" else "1001")
    successor = fill(option("next", "open", 2, price=3, strike=101), "roll")
    final = option("next-close", "close", 3, price=2, target="next", strike=101)
    if conflict == "missing_order":
        final = replace(final, raw_payload={**final.raw_payload, "futu_account_id": "2002"})
    else:
        final = fill(final, "final", physical="2002" if conflict == "final" else "1001")
    for event in (prior, exit_event, successor, final):
        writer.upsert_trade_event(event)
    data = read(writer, {**V1, "roll_step_links": [link("close", "next")]})
    home, = data["homepage"]
    # The other verified leg remains, but a different real account cannot
    # close this lot or prove its contribution to a roll.
    assert val(home["behavior"], "known_subtotal") == (100 if conflict else 200)
    assert val(home["earnings"], "verified_subtotal") == (100 if conflict else 200)
    row, = data["detail"]["rows"]
    if conflict:
        assert home["behavior"]["net_pnl"]["value"] is None
        assert "execution_physical_account_conflict" in home["behavior"]["net_pnl"]["missing_reasons"]
        assert rates(data, (0, 0), (0, 0), None)["pending_n"] == 1
        assert "branch_order_conflict" in row["current_cycle_pnl"]["missing_reasons"]
    else:
        rates(data, (1, 1), (1, 1), "0.00")
        assert val(row, "closed_cycle_pnl") == 200


def test_proven_stock_held_with_unavailable_settlement_cost_is_an_unpriced_open_branch(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "settlement-cost.sqlite3")
    receipt = settlement("buy")
    receipt.pop("fees")
    receipt["fee_provenance"] = {"basis": "missing", "source": "synthetic", "reason": "not posted"}
    writer.upsert_trade_event(option("put", "open", -3, price=2))
    writer.upsert_trade_event(option("assignment", "assignment", -2, target="put", settlement=receipt))
    population(writer, [1], [])
    data = read(writer, V1)
    q = rates(data, (1, 1), (1, 1), "0.00")
    assert q["open_pending_n"] == q["open_n"] == 1
    assert not q["pending_n"] and not q["historical_unresolved_n"]
    held, = [x for x in data["detail"]["rows"] if x["status"] == "open"]
    assert "actual_stock_settlement_fee_missing" in held["current_cycle_pnl"]["missing_reasons"]


@pytest.mark.parametrize("after", [False, True])
def test_both_fractions_and_open_mark_follow_the_same_book_boundary(tmp_path, after):
    from test_evaluation_cutoff import BOOK, TICK, book, current

    writer = SQLiteOptionPositionsRepository(tmp_path / "boundary.sqlite3")
    side = "after_events" if after else "before_events"
    opened = option("open", "open", 3, price=2)
    writer.upsert_trade_event(opened)
    writer.upsert_trade_event(replace(option("end", "close", 28, price=3, target="open"), event_time_ms=TICK))
    writer.upsert_trade_event(replace(option("later", "open", 29, price=10), event_time_ms=TICK + 1))
    population(writer, [1], [])
    facts = {**V1, "physical_account_bindings": [BOOK], "custody_observations": [book(balance_boundary=side)],
             "supplemental_valuation_marks": [{**mark(opened, price, at), "balance_boundary": side, "fact_id": str(at)}
                                               for at, price in ((TICK, 1), (TICK + 1, 8))]}
    auto = current(writer, facts, eval_view="cycle")
    assert auto["period"]["snapshot_status"] == "matched" and auto["period"]["valuation_end_at_ms"] == TICK
    expected = (1, 2) if after else (1, 1)
    q = rates(auto, expected, (1, 2) if after else (2, 2), "0.00")
    assert q["open_n"] == int(not after)
    row, = [r for r in auto["detail"]["rows"] if r["open_event_id"] == "open"]
    assert val(row, "current_cycle_pnl") == (-100 if after else 100)
    assert all(r["open_event_id"] != "later" for r in auto["detail"]["rows"])


@pytest.mark.parametrize("prior", [False, True])
def test_roll_replay_and_competing_claims_share_the_step_evidence_rule(tmp_path, prior):
    writer = SQLiteOptionPositionsRepository(tmp_path / "claims.sqlite3")
    for event in (option("old", "open", -6, price=3), option("stop", "close", -2, price=4, target="old"),
                  option("new", "open", -1 if prior else 1, strike=90, price=3),
                  option("end", "close", 2, strike=90, price=1, target="new")):
        writer.upsert_trade_event(event)
    proof = link("stop", "new")
    correct = read(writer, {**V1, "roll_step_links": [proof, proof]})
    rates(correct, (1, 1), (1, 1), "0.00")
    assert val(correct["detail"]["rows"][0], "closed_cycle_pnl") == 100
    for rows in ([proof, dict(proof, fact_id="conflicting-claim")],
                 [dict(proof, fact_id="conflicting-claim"), proof]):
        disputed = read(writer, {**V1, "roll_step_links": rows})
        assert rates(disputed, (0, 0), (0, 0), None)["pending_n"] == 1
        assert disputed["homepage"][0]["behavior"] == correct["homepage"][0]["behavior"]
        if not prior:
            steps = disputed["analysis"]["trade_quality"]["details"]["roll_steps"]
            assert len(steps) == 2 and all("roll_leg_reused" in r["paired_net_cash"]["missing_reasons"] for r in steps)


@pytest.mark.parametrize("complete", [True, False])
def test_parent_fill_allocated_to_two_entries_is_not_two_independent_exits(tmp_path, monkeypatch, complete):
    from domain.domain.trade_execution import ledger_execution_event_set_is_complete
    from src.application.ledger.read_only_evidence import open_performance_query_repo

    writer = SQLiteOptionPositionsRepository(tmp_path / "parent.sqlite3")
    for identity, day, price in (("a", 1, 2), ("b", 2, 3)):
        writer.upsert_trade_event(fill(option(identity, "open", day, price=price), "group-entry"))
    parent = fill(option("parent", "close", 3, target="a", price="2.25", contracts=2), "group-exit")
    exits = []
    for index, identity in enumerate(("a", "b"), start=1):
        event = option("x" + identity, "close", 3, target=identity, price="2.25")
        raw = {**parent.raw_payload, "broker_deal_completion": {
            "split_count": 2, "expected_contracts": 2, "split_index": index, "allocated_contracts": 1},
            "close_target_resolution": {"record_ids": ["a", "b"], "contracts_to_close": 2}}
        exits.append(replace(event, raw_payload=raw))
    assert ledger_execution_event_set_is_complete([e.to_dict() for e in exits])
    for event in exits:
        writer.upsert_trade_event(event)
    if not complete:
        # The writer rejects duplicate split indexes today. Emulate an older
        # inconsistent ledger in the read snapshot, without changing the rows.
        repo = open_performance_query_repo(writer.db_path)
        frozen = repo.read_evaluation_inputs()
        for row in frozen["trade_events"]:
            if row["event_type"] == "close":
                row["raw_payload"]["broker_deal_completion"]["split_index"] = 1
        monkeypatch.setattr(type(repo), "read_evaluation_inputs", lambda self, **scope: frozen)
    data = read(writer, V1)
    if complete:
        rates(data, (1, 1), (1, 1), "0.00")
        row, = data["detail"]["rows"]
        assert val(row, "closed_cycle_pnl") == 50 and row["contracts"] == 2 and len(row["allocation_ids"]) == 2
    else:
        rates(data, (0, 0), (0, 0), None)
        assert data["homepage"][0]["behavior"]["unverified_execution_lots"] == 2
        assert data["homepage"][0]["behavior"]["classified_lots"] == 2
        assert data["homepage"][0]["behavior"]["known_subtotal"]["value"] is None
        row, = data["detail"]["rows"]
        assert row["status"] == "pending" and row["current_cycle_pnl"]["value"] is None
        assert len(row["allocation_ids"]) == 2


def test_duplicate_opening_never_exposes_two_valued_remainders(tmp_path, monkeypatch):
    from src.application.ledger.read_only_evidence import open_performance_query_repo

    writer = SQLiteOptionPositionsRepository(tmp_path / "alias.sqlite3")
    event = fill(option("base", "open", 1, price=2), "entry")
    writer.upsert_trade_event(event)
    repo = open_performance_query_repo(writer.db_path)
    frozen = repo.read_evaluation_inputs()
    original, = frozen["trade_events"]
    frozen["trade_events"].append({**original, "event_id": "duplicate", "lot_id": "duplicate"})
    monkeypatch.setattr(type(repo), "read_evaluation_inputs", lambda self, **scope: frozen)
    data = read(writer, {**V1, "supplemental_valuation_marks": [mark(event, 1)]})
    rates(data, (0, 0), (0, 0), None)
    lots = data["accounting"]["contributions"]["option_lots"]
    assert len(lots) == 2
    for lot in lots:
        assert lot["remaining_option_pnl"]["value"] is None
        assert "execution_allocation_unverified" in lot["remaining_option_pnl"]["missing_reasons"]


@pytest.mark.parametrize("currency", ["USD", "usd", None])
def test_the_confirmed_stock_sale_sets_cc_completion_independently_of_collateral_release(tmp_path, currency):
    writer = SQLiteOptionPositionsRepository(tmp_path / "deliver.sqlite3")
    at = START + 2 * DAY
    receipt = {**settlement("sell", 100, BATCH), "event_time_ms": at}
    if currency is None:
        receipt.pop("currency")
    else:
        receipt["currency"] = currency
    for event in (option("put", "open", -7, price=1),
                  option("assignment", "assignment", -6, target="put", settlement=settlement("buy")),
                  option("cc", "open", -5, option_type="call", strike=100, price=".01", fee=2),
                  option("called", "assignment", -3, option_type="call", strike=100, target="cc", settlement=receipt)):
        writer.upsert_trade_event(event)
    before = START - 10 * DAY
    facts = {**V1, "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True,
        "covered_kinds": ["dividend"], "status": "completeness_proven", "start_at_ms": before,
        "end_exclusive_at_ms": END + DAY}]}
    pre = read(writer, facts, EvaluationWindow("statement", before, at))
    assert quality(pre)["pending_n"] == 1 and not quality(pre)["closed_n"]
    for period in (WINDOW, EvaluationWindow("statement", before, END),
                   EvaluationWindow("statement", at, END), EvaluationWindow("observation", before, at)):
        data = read(writer, facts, period)
        rates(data, (1, 2), (1, 2), "0.00")
        sale, = data["accounting"]["contributions"]["assigned_stock"]["sales"]
        assert {r["completed_at_ms"] for r in data["detail"]["rows"]} == {sale["event_at"]} == {at}
        assert {r["strategy"]: val(r, "closed_cycle_pnl") for r in data["detail"]["rows"]} == {"csp": 600, "cc": -1}
    assert not read(writer, facts, EvaluationWindow("observation", at, END))["detail"]["rows"]


@pytest.mark.parametrize("field", ["deal_id", "source_deal_id", "futu_deal_id"])
@pytest.mark.parametrize("phase", ["open", "close"])
@pytest.mark.parametrize("separate", [False, True])
def test_real_legacy_trade_aliases_carry_the_same_order_proof(tmp_path, field, phase, separate):
    writer = SQLiteOptionPositionsRepository(tmp_path / "alias.sqlite3")
    if phase == "close":
        writer.upsert_trade_event(fill(option("entry", "open", 1, price=2, contracts=2), "77"))
    for n, price in enumerate(("1", "2.50")):
        deal = str(101 + n)
        event = option("futu:lx:1001:" + deal, phase, 3 + n, price=price, target="entry" if phase == "close" else None)
        raw = {**event.raw_payload, "order_id": str(88 + n * separate), "futu_account_id": "1001", "trd_env": "REAL",
               "code": "US.SYNTH261030P95000", "qty": 1, "price": price, "trd_side": event.side.upper(), field: deal}
        writer.upsert_trade_event(replace(event, raw_payload=raw, source="opend_push"))
    marks = [mark(event, 2)] if phase == "open" else []
    data = read(writer, {**V1, "supplemental_valuation_marks": marks})
    current = (1, 2) if separate else (int(phase == "close"), 1)
    rates(data, current if phase == "close" else (0, 0), current, "0.00" if phase == "close" else None)
    expected = 50 if phase == "close" else -50
    assert val(data["homepage"][0]["behavior"], "net_pnl") == expected
    assert sum(val(row, "current_cycle_pnl") for row in data["detail"]["rows"]) == expected


@pytest.mark.parametrize("mode", ["statement", "observation"])
@pytest.mark.parametrize(("day", "closed", "pnls"), [
    (2, (0, 0), []), (3, (0, 0), []), (4, (2, 2), [10, 100]), (5, (2, 2), [10, 100]), (7, (1, 2), [-50, 100])])
def test_linked_income_is_allocated_only_to_branches_still_active_at_booking(tmp_path, mode, day, closed, pnls):
    writer = SQLiteOptionPositionsRepository(tmp_path / "income-date.sqlite3")
    for event in (option("p", "open", 1, price=2, contracts=2),
                  option("x", "close", 3, target="p", price=1), option("y", "close", 5, target="p", price="2.50")):
        writer.upsert_trade_event(event)
    facts = {**V1, "corporate_actions_and_income": [linked_income("p", 60, day)]}
    data = read(writer, facts, EvaluationWindow(mode, START, END))
    q = rates(data, closed, closed, "0.00" if pnls else None)
    assert q["pending_n"] == 2 - len(pnls)
    assert sorted(val(row, "closed_cycle_pnl") for row in data["detail"]["rows"] if row["status"] == "completed") == pnls
    assert val(data["homepage"][0]["behavior"], "net_pnl") == 110


@pytest.mark.parametrize("day", [-1, 0])
def test_earlier_income_cannot_claim_later_openings(tmp_path, day):
    writer = SQLiteOptionPositionsRepository(tmp_path / "before-opening.sqlite3")
    for event in (option("p", "open", 1, price=2, contracts=2),
                  option("x", "close", 3, target="p", price=1), option("y", "close", 5, target="p", price="2.50")):
        writer.upsert_trade_event(event)
    facts = {**V1, "corporate_actions_and_income": [linked_income("p", 60, day)]}
    data = read(writer, facts)
    rates(data, (1, 2), (1, 2), "0.00")
    assert sorted(val(row, "closed_cycle_pnl") for row in data["detail"]["rows"]) == [-50, 100]
    assert val(data["homepage"][0]["behavior"], "known_subtotal") == 50


@pytest.mark.parametrize("form", ["statement", "observation"])
@pytest.mark.parametrize(("fee", "when", "pair", "pending", "amounts"), [
    ("buy", None, (0, 1), 1, [-50]),
    ("buy", -1, (0, 0), 2, []),
    ("buy", 0, (0, 0), 2, []),
    ("buy", 1, (1, 1), 1, [10]),
    ("buy", DAY, (1, 1), 1, [10]),
    ("buy", 6 * DAY, (0, 1), 1, [-50]),
    ("sell", DAY, (1, 1), 1, [10]),
    ("verified", DAY, (2, 2), 0, [10, 600]),
    ("wrong_batch", DAY, (0, 0), 2, []),
])
def test_stock_exit_limits_other_income_even_with_a_missing_receipt_fee(tmp_path, form, fee, when, pair, pending, amounts):
    from test_evaluation_inventory_proof import direct_sale

    writer = SQLiteOptionPositionsRepository(tmp_path / "exit-time.sqlite3")
    purchase = settlement("buy")
    sale = direct_sale(day=4, target_stock_lot_id="unknown" if fee == "wrong_batch" else BATCH)
    if fee in ("buy", "sell"):
        row = purchase if fee == "buy" else sale
        row.pop("fees")
        row["fee_provenance"] = {"basis": "missing", "source": "synthetic", "reason": "not posted"}
    for row in (option("put", "open", 1, price=2, contracts=2),
                option("assignment", "assignment", 3, target="put", settlement=purchase),
                option("exit", "close", 9, target="put", price="2.50")):
        writer.upsert_trade_event(row)
    writer.upsert_assigned_stock_event(sale)
    at = START + 4 * DAY
    income = [{**SCOPE, "kind": "coverage", "all_stock_lots": True, "covered_kinds": ["dividend"],
               "status": "completeness_proven", "start_at_ms": START - DAY, "end_exclusive_at_ms": END + DAY}]
    if when is not None:
        income.append(linked_income("put", 60, 4, at_ms=at + when))
    facts = {**V1, "corporate_actions_and_income": income}
    data = read(writer, facts, EvaluationWindow(form, START, END))
    q = rates(data, pair, pair, "0.00" if amounts else None)
    assert q["pending_n"] == pending and q.get("holding_pending_n", 0) == int(fee == "wrong_batch")
    assert not q["open_n"] and not q["open_pending_n"]
    details = data["detail"]["rows"]
    assert sorted(val(r, "closed_cycle_pnl") for r in details if r["status"] == "completed") == amounts
    if fee == "buy":
        stock, = data["accounting"]["contributions"]["assigned_stock"]["lots"]
        assert stock["cycle_closed"] and stock["shares_remaining"] == 0 and stock["closed_at_ms"] == at
        linked, = [r for r in details if r["stock_lot_ids"]]
        assert linked["status"] == "pending" and linked["current_cycle_pnl"]["value"] is None
        assert "actual_stock_settlement_fee_missing" in linked["current_cycle_pnl"]["missing_reasons"]
        # After the proven sale, the open option alone can claim new income.
        if when == DAY:
            after = read(writer, facts, EvaluationWindow(form, at + 1, END))
            assert rates(after, pair, pair, "0.00")["pending_n"] == 0
            lone, = after["detail"]["rows"]
            assert val(lone, "closed_cycle_pnl") == 10


def test_invalid_cross_strategy_and_cyclic_roll_links_never_swallow_losses(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "cross-roll.sqlite3")
    for event in (
        option("win", "open", 1, price="2", symbol="WIN"),
        option("win-x", "close", 4, target="win", price="1", symbol="WIN"),
        option("loss", "open", 1, price="2", symbol="LOSS"),
        option("loss-x", "close", 4, target="loss", price="7", symbol="LOSS"),
        option("other", "open", 4, price="3", symbol="LOSS", strategy="other"),
        option("other-x", "close", 8, target="other", price="1", symbol="LOSS"),
    ):
        writer.upsert_trade_event(event)
    data = read(writer, {**V1, "roll_step_links": [link("loss-x", "other")]})
    q = quality(data)
    assert q["closed_n"] == 1 and q["pending_n"] == 1 and q["sample_only"] is True
    assert q["completed_win_rate"]["status"] == "partial_warning"
    by_id = {row["open_event_id"]: row for row in data["detail"]["rows"]}
    assert set(by_id) == {"win", "loss"}
    assert by_id["win"]["status"] == "completed" and val(by_id["win"], "closed_cycle_pnl") == 100
    assert by_id["loss"]["status"] == "pending"
    assert by_id["loss"]["closed_cycle_pnl"]["missing_reasons"] == ["roll_branch_allocation_unverified"]
    extremes = data["analysis"]["account_risk"]["accounts"][0]["metrics"]["single_trade_extremes"]["populations"][0]
    assert extremes["max_loss_amount"]["status"] == "paused_missing_evidence"
    assert "complete_cycle_population_unverified" in extremes["max_loss_amount"]["missing_reasons"]

    cyc = SQLiteOptionPositionsRepository(tmp_path / "cycle-roll.sqlite3")
    for event in (
        option("a", "open", 2, price="2", symbol="CYC"),
        option("xa", "close", 2, target="a", price="1", symbol="CYC"),
        option("b", "open", 2, price="2", symbol="CYC", strike="90"),
        option("xb", "close", 2, target="b", price="7", symbol="CYC", strike="90"),
    ):
        cyc.upsert_trade_event(event)
    looped = read(cyc, {**V1, "roll_step_links": [link("xa", "b"), link("xb", "a")]})
    assert quality(looped)["closed_n"] == 0 and quality(looped)["pending_n"] == 2
    assert len(looped["detail"]["rows"]) == 2
    assert all(r["status"] == "pending" and "roll_branch_allocation_unverified" in r["closed_cycle_pnl"]["missing_reasons"]
               for r in looped["detail"]["rows"])
