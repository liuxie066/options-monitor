"""Direction is a classification of effective fills. Documentary and group proofs remain independent."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json

import pytest

from src.application.ledger.read_only_evidence import open_performance_query_repo
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_evaluation_attribution_evidence import BOUND, V1
from test_evaluation_behavior import void
from test_evaluation_branch_rates import fill, mark, rates, read
from test_evaluation_paired_branches import paired, exit_leg
from test_evaluation_phase1 import SCOPE, START, option, report, val


def frozen_ledger(writer, monkeypatch):
    reader = open_performance_query_repo(writer.db_path)
    source = reader.read_evaluation_inputs()
    monkeypatch.setattr(type(reader), "read_evaluation_inputs", lambda *_args, **_kw: deepcopy(source))
    return {event["event_id"]: event for event in source["trade_events"]}


@pytest.mark.parametrize("source_order", [False, True])
@pytest.mark.parametrize("field", [None, "price", "quantity", "physical"])
def test_disputed_exit_only_withholds_its_own_allocation(tmp_path, source_order, field):
    writer = SQLiteOptionPositionsRepository(tmp_path / "partial.sqlite3")
    opening = fill(option("entry", "open", 1, price=2, contracts=2, strategy=None), "entry")
    writer.upsert_trade_event(opening)
    exit_leg(writer, opening, price="2.5", count=1, day=2)
    exit_event = fill(option("other", "close", 4, price=1, target="entry"), "exit",
                      physical="1002" if field == "physical" else "1001")
    raw = exit_event.to_dict()["raw_payload"]
    execution = raw["execution_input"]
    if not source_order:
        execution.pop("external_order_id")
        execution.pop("external_order_namespace")
    if field in ("price", "quantity"):
        execution[field] = "3" if field == "price" else "2"
    writer.upsert_trade_event(replace(exit_event, raw_payload=raw))
    data = read(writer, V1)
    home, = data["homepage"]
    lot, = data["accounting"]["contributions"]["option_lots"]
    assert lot["strategy"] == "csp" and home["behavior"]["classified_lots"] == 1
    assert val(home["earnings"], "verified_subtotal") == val(home["behavior"], "known_subtotal") == (
        -50 if field else 50)
    if field:
        reason = "execution_" + ("physical_account" if field == "physical" else field) + "_conflict"
        assert lot["terminal_execution_reasons"] == [reason]
        assert home["earnings"]["net_pnl"]["value"] is home["behavior"]["open_contracts"] is None
        assert rates(data, (0, 1), (0, 1), "0.00")["pending_n"] == 1
        assert {r["status"] for r in data["detail"]["rows"]} == {"completed", "pending"}
    else:
        assert val(home["earnings"], "net_pnl") == 50
        rates(data, (1, 2), (1, 2), "0.00")


@pytest.mark.parametrize("kind", ["put", "call"])
def test_duplicate_exits_keep_prior_loss_and_revoke_without_guessing_balance(tmp_path, kind):
    writer = SQLiteOptionPositionsRepository(tmp_path / "duplicate.sqlite3")
    opened = option("entry", "open", 1, price=2, contracts=3, strategy=None, option_type=kind)
    writer.upsert_trade_event(opened)
    exit_leg(writer, opened, count=1, day=2, price="2.5")
    facts = {**V1, "supplemental_valuation_marks": [mark(opened, 2)]}
    for name in ("first", "second"):
        event = option(name, "close", 4, price=1, target="entry", option_type=kind)
        writer.upsert_trade_event(replace(event, raw_payload=dict(
            event.raw_payload, deal_id="same", futu_account_id="1001", trd_env="REAL")))
        if name == "first":
            clean = read(writer, facts)
            rates(clean, (1, 2), (1, 3), "-16.67")
    data = read(writer, facts)
    view = data["homepage"][0]["behavior"]
    assert view["classified_lots"] == view["unverified_execution_lots"] == 1
    assert view["open_lots"] is view["open_contracts"] is view["net_pnl"]["value"] is None
    assert val(view, "known_subtotal") == -50
    assert rates(data, (0, 1), (0, 1), "0.00")["holding_pending_n"] == 2
    writer.upsert_trade_event(void(event))
    restored = read(writer, facts)
    assert restored["homepage"][0]["behavior"] == clean["homepage"][0]["behavior"]
    rates(restored, (1, 2), (1, 3), "-16.67")


@pytest.mark.parametrize("case", ["clean", "price", "quantity", "other", "order_conflict"])
@pytest.mark.parametrize("first", [True, False])
def test_exit_order_survives_a_disputed_fill_but_not_contradictory_order_identity(tmp_path, case, first):
    writer = SQLiteOptionPositionsRepository(tmp_path / "same-order.sqlite3")
    entry = option("o", "open", -2, contracts=3, price=2, strategy=None)
    writer.upsert_trade_event(fill(entry, "entry"))
    # The independent -50 remains eligible. The two fills of the next
    # order must resolve as a unit, including across the year boundary.
    writer.upsert_trade_event(fill(option("loss", "close", 1, target="o", price="2.5"), "separate"))
    for index in (0, 1):
        bad = first == (index == 0)
        order = "other" if bad and case == "other" else "exit"
        event = fill(option(f"x{index}", "close", -1 if index == 0 else 2, target="o",
                            price="3.5" if bad else "1"), order)
        raw = event.to_dict()["raw_payload"]
        raw.update(order_id=order, external_order_namespace="futu.order", futu_account_id="1001",
                   trd_env="REAL", deal_id=f"private-x{index}")
        if bad and case != "clean":
            raw["execution_input"]["quantity" if case == "quantity" else "price"] = "2"
            if case == "order_conflict":
                raw["order_id"] = "mismatch"
        writer.upsert_trade_event(replace(event, raw_payload=raw))
    facts = {**V1, "physical_account_bindings": [BOUND],
             "supplemental_valuation_marks": [mark(entry, 2, end=START)]}
    result = read(writer, facts)
    home, = result["homepage"]
    if case == "clean":
        rates(result, (0, 2), (0, 2), "0.00")
        assert sorted(val(r, "closed_cycle_pnl") for r in result["detail"]["rows"]) == [-50, -50]
    elif case in ("price", "quantity"):
        assert rates(result, (0, 1), (0, 1), "0.00")["pending_n"] == 1
        held, = [r for r in result["detail"]["rows"] if r["status"] == "pending"]
        assert held["contracts"] == 2 and held["current_cycle_pnl"]["value"] is None
    else:
        # An independent earlier exit falls outside the year. Conflicting
        # order fields cannot establish a shared order either.
        expected = (1, 2) if first else (0, 1)
        rates(result, expected, expected, "0.00")
    if case != "clean":
        assert val(home["earnings"], "verified_subtotal") == (50 if first else -50)
        assert home["earnings"]["net_pnl"]["value"] is None
        if first:
            lot, = result["accounting"]["contributions"]["option_lots"]
            assert lot["opening_signed_value"]["value"] is None


@pytest.mark.parametrize("kind", ["put", "call"])
@pytest.mark.parametrize("cause,offset", [("clean", -1), ("duplicate", -1), ("price", -1),
                                         ("duplicate", 0), ("price", 1), ("undo", -1)])
def test_unresolved_release_blocks_occupation_without_moving_the_old_trade_into_period(
        tmp_path, kind, cause, offset):
    writer = SQLiteOptionPositionsRepository(tmp_path / "occupation.sqlite3")
    old = option("old", "open", -3, contracts=2, price=2, strategy=None, option_type=kind)
    writer.upsert_trade_event(fill(old, "entry"))
    for index in (1, 2):
        event = replace(option(f"x{index}", "close", 0, target="old", price=1, option_type=kind),
                        event_time_ms=START + offset)
        if cause == "price":
            event = fill(event, f"exit{index}")
            raw = event.to_dict()["raw_payload"]
            if index == 2:
                raw["execution_input"]["price"] = "3"
        else:
            raw = dict(event.raw_payload, deal_id=f"fill{index}" if cause == "clean" else "same",
                       futu_account_id="1001", trd_env="REAL")
        writer.upsert_trade_event(replace(event, raw_payload=raw))
    if cause == "undo":
        writer.upsert_trade_event(void(event))
    peer = option("peer", "open", -2, symbol="OTHER", price=2, strategy=None)
    writer.upsert_trade_event(peer)
    facts = {**V1, "physical_account_bindings": [BOUND],
             "settlement_confirmations": [dict(SCOPE, kind="contract_terms", source_trade_event_id=e.event_id,
                                                delivery_shares_per_contract=100) for e in (old, peer)],
             "supplemental_valuation_marks": [mark(peer, 2, end=START), mark(peer, 1),
                                                mark(old, 2, end=START), mark(old, 2)]}
    data = report(writer, facts, accounts=("lx",), eval_view="collateral")
    home, = data["homepage"]
    capital = home["capital_efficiency"]
    if offset < 0 and cause != "undo":
        assert home["behavior"]["lots"] == 1 and val(home["behavior"], "known_subtotal") == 100
    if cause in ("duplicate", "price"):
        prior, = [r for r in data["detail"]["rows"] if r["open_event_id"] == "old"]
        assert prior["contracts_open"] is None
        # For a Call still open at the first millisecond, missing stock
        # allocation is the earlier blocker, before the disputed release.
        reason = ("cc_occupation_allocation_missing" if kind == "call" and offset > 0
                  else "execution_allocation_unverified")
        for key in ("full_period_average", "holding_period_average", "full_period_return", "holding_period_return"):
            assert capital[key]["value"] is None
            assert capital[key]["missing_reasons"] == [reason]
    elif cause == "undo" and kind == "call":
        assert "cc_occupation_allocation_missing" in capital["full_period_average"]["missing_reasons"]
    else:
        expected = 19000 if cause == "undo" else 9500
        assert val(capital, "full_period_average") == val(capital, "holding_period_average") == expected
        assert val(capital, "full_period_return") == Decimal(100) / expected


@pytest.mark.parametrize("boundary", ["statement", "observation"])
@pytest.mark.parametrize("cause", ["duplicate", "price"])
@pytest.mark.parametrize("difference", [None, "strategy", "symbol", "currency"])
def test_inactive_exit_gap_reaches_matching_occupation_scopes_only(tmp_path, boundary, cause, difference):
    from domain.domain.performance.evaluation_window import EvaluationWindow
    from src.application.futu_position_book import evidence_digest
    from test_evaluation_phase1 import END

    writer = SQLiteOptionPositionsRepository(tmp_path / "selected.sqlite3")
    after = int(boundary == "observation")
    window = EvaluationWindow(boundary, START - after, END - after)
    currency = "HKD" if difference == "currency" else "USD"
    previous = option("old", "open", -3, contracts=2, price=2, strategy=None, currency=currency,
                      symbol="OTHER" if difference == "symbol" else "SYNTH",
                      option_type="call" if difference == "strategy" else "put")
    peer = option("peer", "open", -2, account="peer", price=2, strategy=None)
    writer.upsert_trade_event(fill(previous, "entry-a"))
    writer.upsert_trade_event(fill(peer, "entry-b", physical="1002"))
    for i in (1, 2):
        event = replace(option(f"x{i}", "close", 0, price=1, target="old", currency=currency,
                               option_type=previous.contract_key.option_type,
                               symbol=previous.contract_key.underlying_symbol), event_time_ms=START - 1)
        if cause == "price":
            event = fill(event, f"exit{i}")
            raw = event.to_dict()["raw_payload"]
            if i == 2:
                raw["execution_input"]["price"] = "3"
        else:
            raw = dict(event.raw_payload, futu_account_id="1001", trd_env="REAL", deal_id="same")
        writer.upsert_trade_event(replace(event, raw_payload=raw))
    facts = {**V1, "physical_account_bindings": [dict(BOUND, currency=currency),
             dict(BOUND, account="peer", physical_account_ref=evidence_digest(["futu", "REAL", "1002"]))],
             "settlement_confirmations": [dict(SCOPE, account="peer", kind="contract_terms",
                source_trade_event_id="peer", delivery_shares_per_contract=100)],
             "supplemental_valuation_marks": [dict(mark(peer, price, end=at), account="peer",
                balance_boundary=window.balance_boundary, fact_id=f"mark-{price}")
                for price, at in [(2, START - after), (1, END - after)]]}

    def verify(row, missing):
        cap = row["capital_efficiency"]
        for key in ("full_period_average", "holding_period_average", "full_period_return", "holding_period_return"):
            if missing:
                assert cap[key]["value"] is None and cap[key]["missing_reasons"] == ["execution_allocation_unverified"]
            else:
                assert val(cap, key) == (9500 if key.endswith("average") else Decimal(100) / 9500)

    for accounts in (("peer",), ("lx", "peer")):
        combined = len(accounts) == 2 and difference != "currency"
        data = report(writer, facts, accounts=accounts, period=window, eval_view="account")
        home, = [r for r in data["homepage"] if r["currency"] == "USD"]
        assert {r["account"] for r in home["physical_accounts"]} == (set(accounts) if combined else {"peer"})
        assert home["behavior"]["lots"] == 1 and val(home["earnings"], "verified_subtotal") == 100
        verify(home, combined)
        peer_row, = data["detail"]["rows"]
        assert peer_row["account"] == "peer"
        verify(peer_row, False)
        for dimension in ("strategy", "symbol"):
            row, = report(writer, facts, accounts=accounts, period=window, eval_view=dimension)["detail"]["rows"]
            verify(row, combined and dimension != difference)


@pytest.mark.parametrize("opening_mark", [None, 4])
def test_disputed_carry_keeps_only_independently_marked_period_change(tmp_path, opening_mark):
    writer = SQLiteOptionPositionsRepository(tmp_path / "carry.sqlite3")
    entry = option("entry", "open", -1, price=2, contracts=2, strategy=None)
    writer.upsert_trade_event(entry)
    exit_leg(writer, entry, count=1, day=2, price="2.5", fee="1")
    second = fill(option("other", "close", 4, price=1, target="entry"), "second")
    raw = second.to_dict()["raw_payload"]
    raw["execution_input"]["price"] = "3"
    writer.upsert_trade_event(replace(second, raw_payload=raw))
    data = read(writer, {**V1, "supplemental_valuation_marks": [mark(entry, opening_mark, end=START)] if opening_mark else []})
    rates(data, (0, 1), (0, 1), "0.00")
    completed, = [r for r in data["detail"]["rows"] if r["status"] == "completed"]
    assert val(completed, "closed_cycle_pnl") == -51
    carry = data["homepage"][0]["behavior"]["by_opening"]["carry_in"]
    assert carry["net_pnl"]["value"] is None
    if opening_mark:
        assert val(carry, "known_subtotal") == 149
    else:
        assert carry["known_subtotal"]["value"] is None


@pytest.mark.parametrize("alias", ["o", "private-peer"])
def test_legacy_alias_in_same_namespace_cannot_reuse_another_fill(tmp_path, alias):
    writer = SQLiteOptionPositionsRepository(tmp_path / "legacy.sqlite3")
    entry = option("futu:lx:1001:o", "open", 1, price=2, strategy=None)
    writer.upsert_trade_event(replace(entry, raw_payload=dict(
        entry.raw_payload, futu_account_id="1001", trd_env="REAL", deal_id="o",
        external_id_namespace="futu.deal", external_execution_id=alias)))
    exit_leg(writer, entry)
    peer = fill(option("peer", "open", 1, price=2, strategy=None), "order")
    writer.upsert_trade_event(peer)
    exit_leg(writer, peer)
    data = read(writer, {**V1, "physical_account_bindings": [BOUND]})
    n = 2 if alias == "o" else 1
    home, = data["homepage"]
    assert home["behavior"]["classified_lots"] == n
    assert val(home["earnings"], "verified_subtotal") == 100 * n
    rates(data, (n, n), (n, n), "0.00")


@pytest.mark.parametrize("symbol,currency,market,multiplier", [
    ("0700.HK", "HKD", "HK", 500), ("US.AAPL", "USD", "US", 100)])
def test_explicit_standard_market_must_match_ledger(tmp_path, monkeypatch, symbol, currency, market, multiplier):
    writer = SQLiteOptionPositionsRepository(tmp_path / "market.sqlite3")
    event = replace(option("open", "open", 1, symbol=symbol, currency=currency,
                           price=Decimal(200) / multiplier, strategy=None), multiplier=multiplier)
    writer.upsert_trade_event(fill(event, "entry"))
    exit_leg(writer, event)
    events = frozen_ledger(writer, monkeypatch)
    clean = read(writer, V1)
    assert val(clean["homepage"][0]["behavior"], "net_pnl") == 100
    rates(clean, (1, 1), (1, 1), "0.00")
    instrument = events["open"]["raw_payload"]["execution_input"]["instrument_ref"]
    assert instrument["market"] == market
    instrument["market"] = "US" if market == "HK" else "HK"
    conflict = read(writer, V1)
    lot, = conflict["accounting"]["contributions"]["option_lots"]
    assert lot["execution_gap"] == "execution_market_conflict"
    assert conflict["homepage"][0]["behavior"]["known_subtotal"]["value"] is None
    rates(conflict, (0, 0), (0, 0), None)


@pytest.mark.parametrize("description_conflict", [False, True])
@pytest.mark.parametrize("execution", [
    "normal", "price", "historical", "physical", "simulation", "alias", "identity", "wrong_identity", "legacy_alias",
])
def test_opening_proof_precedes_label_resolution(tmp_path, monkeypatch, execution, description_conflict):
    writer = SQLiteOptionPositionsRepository(tmp_path / "cases.sqlite3")
    candidate = option("opening", "open", 1, price=2)
    writer.upsert_trade_event(candidate if execution == "historical" else fill(candidate, "broker-order"))
    writer.upsert_trade_event(option("close", "close", 2, target="opening", price=1))
    events = frozen_ledger(writer, monkeypatch)
    raw = events["opening"]["raw_payload"]
    if description_conflict:
        raw["strategy_snapshot"] = {"strategy": "cc"}
    if execution != "historical":
        source = raw["execution_input"]
        source.pop("external_order_id", None)
        source.pop("external_order_namespace", None)
        if execution == "price":
            source["price"] = "3"
        if execution == "physical":
            raw["futu_account_id"] = "2002"
        if execution == "simulation":
            raw["trd_env"] = "SIMULATE"
        if execution == "alias":
            raw.update(deal_id="another", external_id_namespace="futu.deal")
        if execution in ("identity", "wrong_identity"):
            raw["execution_input"] = {k: source[k] for k in (
                "broker_account_ref", "external_id_namespace", "external_execution_id")}
            if execution == "wrong_identity":
                raw["execution_id"] = "other"
        if execution == "legacy_alias":
            raw.pop("execution_input")
            raw.update(futu_account_id="1001", trd_env="REAL", deal_id="one", futu_deal_id="two")
    result = read(writer, {**V1, "physical_account_bindings": [BOUND]})
    lot, = result["accounting"]["contributions"]["option_lots"]
    home, = result["homepage"]
    assert ("strategy_attribution_conflict" in lot["intent"]["attribution_reasons"]) == description_conflict
    if execution in {"normal", "historical", "identity"}:
        assert lot["strategy"] == "csp" and lot["attribution"] == "verified"
        assert home["behavior"]["documented_lots"] == int(not description_conflict)
        assert val(home["earnings"], "net_pnl") == val(home["behavior"], "net_pnl") == 100
        rates(result, (1, 1), (1, 1), "0.00")
    else:
        assert lot["attribution"] == "pending" and lot["strategy"] == "unattributed"
        assert home["behavior"]["unverified_execution_lots"] == 1
        assert home["earnings"]["verified_subtotal"]["value"] is home["behavior"]["known_subtotal"]["value"] is None
        assert lot["period_pnl"]["value"] is None
        assert lot["execution_gap"] == {
            "price": "execution_price_conflict", "physical": "execution_physical_account_conflict",
            "simulation": "execution_environment_conflict", "alias": "execution_input_conflict",
            "wrong_identity": "execution_identity_conflict", "legacy_alias": "execution_identity_conflict",
        }[execution]
        rates(result, (0, 0), (0, 0), None)


@pytest.mark.parametrize("family,base", [("csp_lc", "csp"), ("cc_lp", "cc")])
@pytest.mark.parametrize("currency", ["USD", "HKD"])
def test_two_independent_conflicts_on_the_same_paired_fill(tmp_path, monkeypatch, family, base, currency):
    writer = SQLiteOptionPositionsRepository(tmp_path / "same.sqlite3")
    short, long = paired(writer, family, currency=currency, seller=2, long_price=4)
    exit_leg(writer, short)
    exit_leg(writer, long)
    events = frozen_ledger(writer, monkeypatch)
    for description, price in ((False, False), (True, False), (False, True), (True, True)):
        raw = fill(short, "entry").to_dict()["raw_payload"]
        source = raw["execution_input"]
        source.pop("external_order_id", None)
        source.pop("external_order_namespace", None)
        if currency == "HKD":
            source["instrument_ref"]["market"] = "HK"
        if description:
            raw["strategy_snapshot"] = {"strategy": "cc" if base == "csp" else "csp"}
        if price:
            source["price"] = "3" if currency == "USD" else "0.6"
        events[short.event_id]["raw_payload"] = raw
        data = read(writer, V1)
        home, = data["homepage"]
        seller = next(row for row in data["accounting"]["contributions"]["option_lots"]
                      if row["open_event_id"] == short.event_id)
        assert ("strategy_attribution_conflict" in seller["intent"]["attribution_reasons"]) == description
        assert seller.get("execution_gap") == ("execution_price_conflict" if price else None)
        assert seller["strategy"] == ("unattributed" if price else base)
        assert home["behavior"]["classified_lots"] == (1 if price else 2)
        assert val(home["earnings"], "verified_subtotal") == (-300 if price else -200)
        assert val(home["behavior"], "known_subtotal") == (-300 if price else -200)
        if price:
            assert seller["period_pnl"]["value"] is None and home["earnings"]["net_pnl"]["value"] is None
            rates(data, (0, 0), (0, 0), None)
        else:
            assert val(seller, "period_pnl") == 100
            rates(data, (1, 1), (1, 1), "0.00")
        if description or price:
            assert not home["by_group"] and home["behavior"]["disputed_pair_lots"] > 0
            assert not read(writer, V1, eval_strategy=family)["detail"]["rows"]
        else:
            group, = home["by_group"]
            assert val(group, "net_pnl") == -200
            assert sorted(val(row, "net_pnl") for row in group["legs"]) == [-300, 100]


@pytest.mark.parametrize("family,base", [("csp_lc", "csp"), ("cc_lp", "cc")])
@pytest.mark.parametrize("currency", ["USD", "HKD"])
@pytest.mark.parametrize("tag", ["explicit", None])
def test_mixed_order_is_one_vote_and_only_group_allocations_reach_the_pair(
        tmp_path, monkeypatch, family, base, currency, tag):
    writer = SQLiteOptionPositionsRepository(tmp_path / "mixed.sqlite3")
    short, long = paired(writer, family, currency=currency, seller=2, long_price=4)
    paired_close = exit_leg(writer, short)
    exit_leg(writer, long)
    other = replace(short, event_id="regular", lot_id="regular",
                    raw_payload=option("regular", "open", 1, strategy=tag, option_type=short.contract_key.option_type).raw_payload)
    writer.upsert_trade_event(other)
    other_close = exit_leg(writer, other, price="3.5")
    events = frozen_ledger(writer, monkeypatch)
    for event, order in ((short, "entry"), (other, "entry"), (paired_close, "exit"), (other_close, "exit")):
        payload = fill(event, order).to_dict()["raw_payload"]
        if currency == "HKD":
            payload["execution_input"]["instrument_ref"]["market"] = "HK"
        events[event.event_id]["raw_payload"] = payload
    result = read(writer, V1)
    rates(result, (0, 1), (0, 1), "0.00")
    home, = result["homepage"]
    assert val(home["earnings"], "net_pnl") == val(home["behavior"], "net_pnl") == -350
    assert val(home["by_group"][0], "net_pnl") == -200
    assert home["behavior"]["documented_lots"] == (3 if tag else 2)
    branch, = read(writer, V1, eval_strategy=base)["detail"]["rows"]
    assert val(branch, "closed_cycle_pnl") == -50 and branch["contracts"] == 2
    assert len(set(branch["allocation_ids"])) == 2 and "group_strategy" not in branch
    for view, field in (("trade", "value"), ("cycle", "closed_cycle_pnl")):
        rows = report(writer, V1, eval_view=view, eval_strategy=family)["detail"]["rows"]
        assert len(rows) == 2 and sum(val(row, field) for row in rows) == -200
        member, = [row for row in rows if row["leg"] == base]
        assert member["contracts"] == 1 and val(member, field) == 100
        if view == "cycle":
            assert member["sample_id"] in branch["allocation_ids"]
    # The valid group member is still worth +100, but cannot win the
    # shared order alone when the unpaired member has disputed economics.
    standard = events[other_close.event_id]["raw_payload"]["execution_input"]
    for field in ("price", "quantity"):
        previous = standard[field]
        standard[field] = "2"
        partial = read(writer, V1)
        rates(partial, (0, 0), (0, 0), None)
        screen, = partial["homepage"]
        assert val(screen["earnings"], "verified_subtotal") == val(screen["by_group"][0], "net_pnl") == -200
        assert screen["earnings"]["net_pnl"]["value"] is None
        member, = [r for r in read(writer, V1, eval_strategy=family)["detail"]["rows"] if r["leg"] == base]
        assert member["contracts"] == 1 and val(member, "closed_cycle_pnl") == 100
        standard[field] = previous
    events[long.event_id]["raw_payload"]["leg_role"] = "wrong"
    after = read(writer, V1)
    assert not after["homepage"][0]["by_group"]
    assert val(after["homepage"][0]["earnings"], "net_pnl") == -350
    rates(after, (0, 1), (0, 1), "0.00")
    assert not read(writer, V1, eval_strategy=family)["detail"]["rows"]
    events[short.event_id]["raw_payload"]["execution_input"]["price"] = "7"
    conflict = read(writer, V1)
    assert val(conflict["homepage"][0]["earnings"], "verified_subtotal") == -450
    rates(conflict, (0, 1), (0, 1), "0.00")


@pytest.mark.parametrize("currency", ["HKD", "USD"])
def test_four_directions_enter_strategy_and_only_sellers_vote(tmp_path, currency):
    writer = SQLiteOptionPositionsRepository(tmp_path / "legs.sqlite3")
    marks = []
    for i, (kind, side, close) in enumerate((
        ("put", "short", "1"), ("call", "short", "2.5"), ("call", "long", "0.5"),
        ("put", "long", "0.5"), ("put", "short", None),
    )):
        opening = option("fill" + str(i), "open", 1, price=2, option_type=kind, currency=currency,
                         side=side, symbol="SYNTH" + str(i), strategy=None)
        writer.upsert_trade_event(opening)
        if close:
            writer.upsert_trade_event(option("x" + str(i), "close", 4, price=close, target=opening.lot_id,
                option_type=kind, currency=currency, side=side, symbol=opening.contract_key.underlying_symbol))
        else:
            marks.append(mark(opening, 3))
    facts = {**V1, "supplemental_valuation_marks": marks}
    data = report(writer, facts, eval_view="strategy")
    rates(data, (1, 2), (1, 3), "-16.67")
    home, = data["homepage"]
    assert val(home["earnings"], "net_pnl") == -350
    assert home["behavior"]["documented_contracts"] == 0 and home["behavior"]["classified_contracts"] == 5
    rows = {r["strategy"]: r for r in data["detail"]["rows"]}
    assert {k: val(r["earnings"], "net_pnl") for k, r in rows.items()} == {
        "csp": 0, "cc": -50, "long_call": -150, "long_put": -150}
    assert rows["csp"]["contracts"] == 2 and rows["csp"]["trade_quality"]["current_profit_share"]["denominator"] == 2
    assert rows["cc"]["trade_quality"]["completed_win_rate"]["numerator"] == 0
    assert all("trade_quality" not in rows[k] for k in ("long_put", "long_call"))
    assert not data["perspectives"]["wheel"]
    assert not home["by_group"] and not home["trade_quality"]["pending_attribution_lots"]
    assert "execution_input" not in json.dumps(data)
    assert Decimal(home["trade_quality"]["open_impact_pp"]["value"]) == Decimal(-100) / 6


@pytest.mark.parametrize(("market", "strategy", "label"), [
    ("hk", "long_call", "Long Call"), ("us", "long_put", "Long Put"),
])
def test_unlabelled_legs_use_the_same_frozen_window_in_every_reader(
        tmp_path, monkeypatch, market, strategy, label):
    from src.application.agent_tools import positions
    from src.application.performance import query_http
    from src.infrastructure.option_performance_client import query_option_performance
    from src.interfaces.cli import option_performance as cli
    from src.interfaces.cli.main import parse_args
    from test_evaluation_cutoff import TICK, control_screen, setup_dispatch
    from test_evaluation_dispatch import call_bot
    from test_performance_query_service import TOKEN, _running

    writer, config, evidence, _ = setup_dispatch(tmp_path, monkeypatch, market)
    args = ["option-performance", "report", "--config-key", market, "--basis", "evaluation",
            "--account", "lx", "--eval-view", "trade", "--eval-strategy", strategy]
    request = {"config_key": market, "account": "lx", "basis": "evaluation",
               "eval_view": "trade", "eval_strategy": strategy}
    with writer._connect() as connection:
        before = list(connection.iterdump())
    local = cli.handle_option_performance_command(parse_args([*args, "--evidence-file", str(evidence)]))

    def check():
        reply, model = call_bot(request)
        assert reply == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)[0]
        assert reply["quality"]["input_digest"] == local["quality"]["input_digest"]
        assert model["period"]["valuation_end_at_ms"] == TICK
        for rows in (local["detail"]["rows"], reply["rows"], model["rows"]):
            assert sorted(row["currency"] for row in rows) == ["HKD", "USD"]
            assert all(row["strategy"] == strategy and row["classification_source"] == "opening_direction"
                       and row["intent"]["attribution"] == "pending" for row in rows)
        assert "fixture-account" not in json.dumps(model)
        text = control_screen(market, "/income lx 评价 交易 " + strategy).response_text
        assert text.count(label) == 2 and "缺期末价" in text

    check()
    server = query_http.create_performance_query_server(
        config_key=market, config_path=config, token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        assert query_option_performance(request, url=url, token=TOKEN)[0] == local
        assert cli.handle_option_performance_command(parse_args(args)) == local
        check()
    with writer._connect() as connection:
        assert list(connection.iterdump()) == before
