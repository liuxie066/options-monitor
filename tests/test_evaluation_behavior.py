"""Openings form one economic view, irrespective of strategy evidence."""
from dataclasses import replace
from decimal import Decimal

import pytest

from domain.domain.lifecycle_allocation import allocate_stock_settlement
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import OptionInstrumentKey, StockInstrumentKey
from src.application.ledger.lifecycle import persist_assignment_events, persist_exercise_events, persist_expire_close_events
from src.application.ledger.lot_resolver import LotCloseSelector, resolve_fifo_close_targets
from src.application.ledger.queries import project_trade_event_log
from src.application.ledger.read_only_evidence import open_performance_query_repo
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.writer_trade_events import _canonical_close_events_for_storage
from test_evaluation_attribution import AT, PERIOD, decision_case
from test_evaluation_inventory_proof import called_away, direct_sale, settlement, spot
from test_evaluation_phase1 import BATCH, DAY, END, SCOPE, START, TradeEvent, example, option, report, val
from test_option_execution_allocation import apply, fill


def by_behavior(home):
    return {r["behavior"]: r for r in home["behavior"]["by_behavior"]}


@pytest.mark.parametrize("extra", [True, "other"])
def test_behavior_covers_unowned_or_excluded_without_claiming_it(tmp_path, extra):
    writer, facts = example(tmp_path, mixed=True, extra=extra)
    result = report(writer, facts, eval_view="behavior")
    assert result["primary_view"] == "behavior"
    home, = result["homepage"]
    view = home["behavior"]
    assert [row["currency"] for row in result["detail"]["rows"]] == ["USD", "USD"]
    assert (view["lots"], view["contracts"], view["sources"], view["open_lots"]) == (3, 3, 5, 0)
    assert view["verified_strategy_lots"] == 2 + int(extra is True) and not view["pending_strategy_lots"]
    assert view["classified_lots"] == 3 and view["documented_lots"] == 2
    assert val(view, "net_pnl") == val(view, "known_subtotal") == 184
    assert val(home["earnings"], "verified_subtotal") == (184 if extra is True else 154)
    assert val(result["accounting"]["equity"]["accounts"][0], "net_pnl") == 384
    assert val(view["components"]["option"], "net_pnl") == 284
    assert val(view["components"]["stock"], "net_pnl") == -100
    assert val(view["components"]["dividend"], "net_pnl") == 0
    assert {k: val(r, "net_pnl") for k, r in by_behavior(home).items()} == {"sell_put": 127, "sell_call": 57}
    assert not result["perspectives"]["wheel"]
    rows = report(writer, facts, eval_view="trade")["detail"]["rows"]
    assert all(r["behavior"] == ("sell_call" if r["open_event_id"] == "cc" else "sell_put") for r in rows)


@pytest.mark.parametrize("allocated", [True, False])
def test_two_assignments_and_covered_call_sale_cannot_double_count_delivery(tmp_path, allocated):
    writer, facts = called_away(tmp_path, target=BATCH if allocated else None)
    home = report(writer, facts)["homepage"][0]
    view = home["behavior"]
    assert (view["lots"], view["contracts"], view["open_contracts"]) == (2, 3, 0)
    assert val(view["components"]["option"], "net_pnl") == 500
    assert val(by_behavior(home)["sell_call"]["components"]["option"], "net_pnl") == 100
    if allocated:
        assert val(view, "net_pnl") == 900
        assert val(by_behavior(home)["sell_put"], "net_pnl") == 800
    else:
        assert view["net_pnl"]["value"] is None and val(view, "known_subtotal") == 500


def test_behavior_uses_unsplit_facts_for_partial_strategy_evidence(tmp_path):
    writer, facts = decision_case(tmp_path, count=2)
    facts["strategy_attribution_links"][0]["contracts"] = 1
    result = report(writer, facts, period=PERIOD, eval_view="trade")
    home, = result["homepage"]
    rows = result["detail"]["rows"]
    assert [r["contracts"] for r in rows] == [2]
    parts = rows[0]["intent"]["allocations"]
    assert [r["contracts"] for r in parts] == [1, 1] and all(val(r, "value") == 30 for r in parts)
    assert all(r["behavior"] == "sell_put" for r in rows)
    view = home["behavior"]
    assert (view["lots"], view["pending_strategy_lots"], view["contracts"], view["sources"]) == (1, 0, 2, 1)
    assert view["documented_lots"] == 0 and view["documented_contracts"] == 1
    assert val(view, "net_pnl") == 60
    assert val(home["earnings"], "verified_subtotal") == 60 and home["earnings"]["pending_amount"]["value"] is None


def test_repeated_single_fill_and_valid_other_fill_under_same_order(tmp_path, monkeypatch):
    writer, facts = decision_case(tmp_path, fills=2)
    before = report(writer, facts, period=PERIOD)["homepage"][0]["behavior"]
    assert val(before, "net_pnl") == 60 and before["lots"] == 2
    # The writer rejects this today. Reproduce the historic alias in the read snapshot only.
    repo = open_performance_query_repo(writer.db_path)
    frozen = repo.read_evaluation_inputs()
    opening = next(r for r in frozen["trade_events"] if r["event_id"] == "fill0")
    frozen["trade_events"].append({**opening, "lot_id": "other-id", "event_id": "other-id"})
    monkeypatch.setattr(type(repo), "read_evaluation_inputs", lambda self, **scope: frozen)
    result = report(writer, facts, period=PERIOD, eval_view="gaps")
    view = result["homepage"][0]["behavior"]
    assert (view["lots"], view["contracts"], view["unverified_execution_lots"]) == (1, 1, 2)
    assert view["net_pnl"]["value"] is None and val(view, "known_subtotal") == 30
    assert {r["open_event_id"] for r in result["detail"]["rows"]
            if "execution_allocation_unverified" in r["reasons"]} == {"fill0", "other-id"}


def test_one_sell_closes_one_and_opens_one_in_real_allocator(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    apply(writer, fill("seed", side="buy", quantity=1, effect="open"))
    split = apply(writer, fill("new", side="sell", quantity=2, time="2026-10-01T14:01:00Z"))
    assert split.action == "open_close"
    event = writer.list_trade_events()[0]
    at = event["event_time_ms"]
    result = report(writer, accounts=(event["contract_key"]["account"],),
                    period=EvaluationWindow("statement", at - 1, at + 100000))
    home, = result["homepage"]
    view = home["behavior"]
    assert (view["lots"], view["contracts"], view["open_contracts"], view["unverified_execution_lots"]) == (2, 2, 1, 0)
    assert set(by_behavior(home)) == {"buy_call", "sell_call"}


def test_both_buy_directions_zero_and_absent_marks_across_markets(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    for kind, currency in (("call", "HKD"), ("put", "USD")):
        params = dict(option_type=kind, currency=currency, side="long", price="2", strategy=None)
        writer.upsert_trade_event(option(kind, "open", 2, **params))
        if kind == "call":
            writer.upsert_trade_event(option("flat", "close", 7, target=kind, **params))
    homes = {h["currency"]: h for h in report(writer)["homepage"]}
    flat = by_behavior(homes["HKD"])["buy_call"]
    assert val(flat, "net_pnl") == 0 and flat["missing_lots"] == 0
    current = by_behavior(homes["USD"])["buy_put"]
    assert current["known_subtotal"]["value"] is current["net_pnl"]["value"] is None
    assert current["fully_unpriced_lots"] == current["open_lots"] == current["open_contracts"] == 1
    assert all(h["risk"]["collateral"]["opening"]["not_applicable"] == 1 for h in homes.values())


def test_assignment_keeps_original_opening_across_statement_boundary(tmp_path):
    writer, facts = example(tmp_path, mixed=True)
    period = EvaluationWindow("statement", START + DAY * 29, END)
    facts["supplemental_valuation_marks"].append({**facts["supplemental_valuation_marks"][-1],
        "effective_at_ms": period.effective_start_at_ms, "fact_id": "prior_end", "price": "93"})
    result = report(writer, facts, period=period, eval_view="trade")
    home, = result["homepage"]
    view = home["behavior"]
    assert view["new_lots"] == view["open_lots"] == view["new_contracts"] == 0
    assert view["lots"] == 1 and "option" not in view["components"]
    assert val(view, "net_pnl") == val(by_behavior(home)["sell_put"], "net_pnl") == 100
    assert {r["open_event_id"] for r in result["detail"]["rows"]} == {"put"}


def test_missing_delivery_is_visible_even_if_strategy_excludes_opening(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    writer.upsert_trade_event(option("other", "open", 1, price="1", strategy="other"))
    writer.upsert_trade_event(option("missing", "assignment", 2, target="other"))
    result = report(writer, eval_view="gaps")
    view = result["homepage"][0]["behavior"]
    assert val(view, "known_subtotal") == 100 and view["net_pnl"]["value"] is None
    assert view["missing_lots"] == 1
    assert any(x["source_kind"] == "delivery" and x["behavior"] == "sell_put" for x in result["detail"]["rows"])


@pytest.mark.parametrize("verified", [True, False])
def test_buy_call_stock_after_exercise_uses_its_own_fee_evidence(tmp_path, verified):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    params = dict(option_type="call", side="long", strategy=None)
    writer.upsert_trade_event(option("call", "open", 1, **params, price="2", fee="3"))
    stock = settlement("buy")
    if verified:
        stock.update(fees="2", fee_provenance={"basis": "actual", "amount": "2", "source": "synthetic"})
    else:
        stock.pop("fee_provenance")
    writer.upsert_trade_event(option("exercise", "exercise", 3, **params, fee="1", target="call", settlement=stock))
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [BOOK],
             "custody_observations": [snapshot(positions=[position(150, 99)])],
             "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True,
                "covered_kinds": ["dividend"], "status": "completeness_proven", "start_at_ms": START,
                "end_exclusive_at_ms": END + 1}]}
    result = report(writer, facts)
    home, = result["homepage"]
    view = by_behavior(home)["buy_call"]
    assert val(view["components"]["option"], "net_pnl") == -204
    assert home["risk"]["collateral"]["opening"]["not_applicable"] == 1
    lot, = result["accounting"]["contributions"]["assigned_stock"]["lots"]
    assert lot["stock_settlement_fee_complete"] is verified
    if verified:
        assert val(view["components"]["stock"], "net_pnl") == 398
        assert val(view, "net_pnl") == 194 and not view["pending_strategy_lots"] and not view["documented_lots"]
    else:
        assert val(view, "known_subtotal") == -204 and view["net_pnl"]["value"] is None
        assert "actual_stock_settlement_fee_missing" in view["net_pnl"]["missing_reasons"]


@pytest.mark.parametrize("valid", [True, False])
def test_assignment_completion_belongs_to_option_not_stock_execution(tmp_path, valid):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    writer.upsert_trade_event(option("put", "open", 1, price="2"))
    stock = {**settlement("buy"), "source_event_id": "delivery", "event_time_ms": START + 3 * DAY}
    assignment = option("terminal", "assignment", 2, target="put", settlement=stock)
    raw = {**assignment.raw_payload, "source_deal_id": "buy-to-close", "futu_account_id": "test",
           "qty": 1, "broker_deal_completion": {"source_deal_id": "buy-to-close", "split_index": 1,
               "expected_contracts": 1 if valid else 2, "allocated_contracts": 1, "split_count": 1}}
    writer.upsert_trade_event(replace(assignment, raw_payload=raw))
    home = report(writer)["homepage"][0]
    view = home["behavior"]
    if valid:
        assert (view["lots"], view["unverified_execution_lots"]) == (1, 0)
        assert val(view, "known_subtotal") == 200
    else:
        assert (view["lots"], view["classified_lots"], view["unverified_execution_lots"]) == (1, 1, 1)
        assert view["open_contracts"] is None
        assert view["known_subtotal"]["value"] is None


@pytest.mark.parametrize("legacy", [True, False])
def test_estimate_is_only_a_memo_and_never_a_real_fee(tmp_path, legacy):
    writer, facts = example(tmp_path, mixed=True)
    proof = {"basis": "estimated", "source": "synthetic-estimate", "reason": "unknown"}
    if not legacy:
        proof["amount"] = "2.404169"
    writer.upsert_assigned_stock_event(direct_sale(target_stock_lot_id=BATCH,
        fees="2.404169" if legacy else "0", fee_provenance=proof))
    home, = report(writer, facts)["homepage"]
    memo = home["behavior"]["estimated_stock_sale_fees"]
    assert memo["legacy_count"] == int(legacy) and memo["count"] == 1
    assert memo["status"] == "estimated" and val(home["behavior"], "estimated_stock_sale_fees") == Decimal("2.404169")
    assert home["behavior"]["net_pnl"]["value"] is home["earnings"]["net_pnl"]["value"] is None
    assert val(home["behavior"], "known_subtotal") == 254


BOOK = {**SCOPE, "environment": "REAL", "physical_account_ref": "fixture-account"}


def position(shares=250, price=94):
    return {"symbol": "SYNTH", "position_side": "long", "total_shares": shares,
            "nominal_price": price, "market_value": shares * price}


def snapshot(**changes):
    return {**BOOK, "kind": "stock", "snapshot_id": "custody", "revision": 1, "observed_at_ms": END,
            "balance_boundary": "before_events", "source": "broker_book", "complete": True,
            "positions": [position()], **changes}


def two_batches(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    writer.upsert_trade_event(option("put", "open", 1, contracts=2, price="2"))
    for event, day in (("assignment", 9), ("assignment2", 10)):
        writer.upsert_trade_event(option(event, "assignment", day, target="put", settlement=settlement("buy")))
    return writer, {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [BOOK.copy()],
        "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": "put",
                                      "delivery_shares_per_contract": 100}],
        "custody_observations": [snapshot()]}


def test_stock_book_needs_quantity_to_cover_all_batches_together_and_no_estimated_dividend(tmp_path):
    writer, facts = two_batches(tmp_path)
    no_mark = report(writer, {**facts, "custody_observations": []})["homepage"][0]["behavior"]
    assert val(no_mark, "known_subtotal") == 400 and no_mark["missing_sources"] == 4
    facts["custody_observations"].extend([snapshot(), snapshot(revision=2)])
    view = report(writer, facts)["homepage"][0]["behavior"]
    assert view["sources"] == 5 and view["missing_sources"] == 2
    assert view["missing_lots"] == 1 and view["fully_unpriced_lots"] == 0
    assert view["net_pnl"]["value"] is None and val(view, "known_subtotal") == 200
    assert val(view["components"]["stock"], "net_pnl") == -200
    assert view["components"]["dividend"]["known_subtotal"]["value"] is None
    facts["custody_observations"].append(snapshot(revision=3, positions=[position(150)]))
    assert report(writer, facts)["homepage"][0]["behavior"] == no_mark


@pytest.mark.parametrize("change", [
    {"revision": 2, "positions": []}, {"physical_account_ref": "other"}, {"environment": "SIMULATE"},
    {"source": "quote"}, {"observed_at_ms": END - 1}, {"balance_boundary": "after_events"}, {"complete": False},
    {"evidence_refs": []}, {"revision": True}, {"positions": [{**position(), "currency": "HKD"}]},
    {"positions": [{**position(), "market_value": 1}]}, {"positions": [position(), position()]},
    {"positions": [position(price=0)]}, {"positions": [position(250.5)]},
])
def test_stock_book_must_match_binding_endpoint_revision_and_amount(tmp_path, change):
    writer, facts = two_batches(tmp_path)
    facts["custody_observations"] = [snapshot(**change)]
    if change.get("revision") == 2:
        facts["custody_observations"].append(snapshot())
    view = report(writer, facts)["homepage"][0]["behavior"]
    assert val(view, "known_subtotal") == 400 and view["missing_sources"] == 4


@pytest.mark.parametrize("variant", ["different_id", "same_id", "conflicting_binding", "duplicate_owner", "other_price"])
def test_disputed_stock_evidence_cannot_pick_favorable_snapshot(tmp_path, variant):
    writer, facts = two_batches(tmp_path)
    if variant in {"different_id", "same_id"}:
        facts["custody_observations"].append(snapshot(snapshot_id="custody" if variant == "same_id" else "elsewhere",
                                                       positions=[position(price=97)]))
    elif variant == "conflicting_binding":
        facts["physical_account_bindings"].append({**BOOK, "physical_account_ref": "different"})
    elif variant == "duplicate_owner":
        facts["physical_account_bindings"].append({**BOOK, "account": "sy"})
    else:
        facts["supplemental_valuation_marks"] = [{**SCOPE, "effective_at_ms": END, "fact_id": "different",
            "price_basis": "broker_book", "instrument_key": StockInstrumentKey("SYNTH", "USD").instrument_key, "price": "97"}]
    view = report(writer, facts)["homepage"][0]["behavior"]
    assert val(view, "known_subtotal") == 400 and view["net_pnl"]["value"] is None


def test_disputed_latest_book_blocks_another_snapshot_until_resolved(tmp_path):
    writer, facts = two_batches(tmp_path)
    observations = facts["custody_observations"]
    observations.extend(snapshot(snapshot_id="second", positions=[position(price=p)]) for p in (97, 95))
    for _ in range(2):
        view = report(writer, facts)["homepage"][0]["behavior"]
        assert view["components"]["stock"]["net_pnl"]["value"] is None
        assert val(view, "known_subtotal") == 400
        observations.reverse()
    observations.append(snapshot(snapshot_id="second", revision=2))
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 200


def void(child):
    return replace(child, event_type="void", event_id="revoke", target_event_id=child.event_id,
                   event_time_ms=END - 1, target_lot_id=None, contracts=0, price=0, raw_payload={})


@pytest.mark.parametrize("change", [{}, {"futu_account_id": "different"}, {"trd_env": "SIMULATE"},
                                     {"broker_account_ref": {"external_account_id": "other"}}])
def test_delivery_matches_physical_account_on_underlying_execution(tmp_path, change):
    writer, facts = decision_case(tmp_path)
    close = next(r for r in writer.list_trade_events() if r["event_id"] == "close0")
    writer.upsert_trade_event(replace(void(TradeEvent.from_dict(close)), event_time_ms=AT + 1002))
    stock = {**settlement("buy"), "symbol": "NVDA", "price": "100", "futu_account_id": "1001",
             "event_time_ms": AT + 2000, **change}
    assignment = option("receipt", "assignment", 3, symbol="NVDA", strike="100", expiration="2026-08-21",
                        target="fill0", settlement=stock)
    writer.upsert_trade_event(replace(assignment, event_time_ms=AT + 1200))
    facts.update(supplemental_valuation_marks=[{**SCOPE, "fact_id": "end", "effective_at_ms": AT + 60000,
        "price": "103", "instrument_key": StockInstrumentKey("NVDA", "USD").instrument_key, "price_basis": "broker_book"}],
        corporate_actions_and_income=[{**SCOPE, "kind": "coverage", "all_stock_lots": True, "status": "completeness_proven",
            "covered_kinds": ["dividend"], "start_at_ms": AT - 60000, "end_exclusive_at_ms": AT + 60001}])
    home, = report(writer, facts, period=PERIOD)["homepage"]
    assert home["behavior"]["verified_strategy_lots"] == 1
    if change:
        assert val(home["earnings"], "verified_subtotal") == val(home["behavior"], "known_subtotal") == 150
        assert home["behavior"]["net_pnl"]["value"] is home["earnings"]["net_pnl"]["value"] is None
    else:
        assert val(home["behavior"], "net_pnl") == val(home["earnings"], "net_pnl") == 450


@pytest.mark.parametrize("case", [
    "valid", "adjusted", "oversold", "revoked", "reused", "wrong_fee", "legacy", "legacy_fee", "legacy_short",
    "price", "symbol", "early", "physical", "account", "broker", "currency", "wrong_side",
])
def test_stock_source_must_cover_exactly_its_effective_children(tmp_path, case):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    size = 150 if case == "adjusted" else 100
    lots = ("first", "second")
    source = {**settlement("buy", 2 * size), "source_event_id": "delivery", "trade_time_ms": START + 4 * DAY}
    source.update({"price": {"price": "90"}, "symbol": {"symbol": "OTHER"}, "early": {"trade_time_ms": START + 2 * DAY},
                   "physical": {"futu_account_id": "another"}, "account": {"account": "sy"}, "broker": {"broker": "other"},
                   "currency": {"currency": "HKD"}, "wrong_side": {"side": "sell"}}.get(case, {}))
    if case == "legacy_fee":
        source.update(fees="1.01", fee_provenance={"basis": "actual", "amount": "1.01", "source": "synthetic"})
    parts = allocate_stock_settlement(source, [{"target_lot_id": key, "contracts_allocated": 1,
                                               "multiplier": size} for key in lots])
    for day, key in enumerate(lots, 1):
        writer.upsert_trade_event(option(key, "open", day, price="2"))
        part = parts[key]
        if case == "wrong_fee" and day == 2:
            part = {**part, "fees": 1}
        event = option("receive-" + key, "assignment", 3, target=key, settlement=part)
        payload = {**event.raw_payload, "case_id": "case", "evidence_id": key if case == "reused" else "proof",
                   "target_lot_id": key, "source_deal_id": "option-" + key, "futu_account_id": "fixture", "qty": 1,
                   "stock_settlement_source": part if case in {"oversold", "reused"} else source,
                   "broker_deal_completion": {"source_deal_id": "option-" + key, "split_count": 1,
                       "split_index": 1, "expected_contracts": 1, "allocated_contracts": 1}}
        if case.startswith("legacy"):
            payload.pop("stock_settlement_source")
            payload["stock_settlement"] = {**source, "shares": 100} if case == "legacy_short" else source
            if case == "legacy_fee":
                payload["evidence_ids"] = [payload.pop("evidence_id")]
        writer.upsert_trade_event(replace(event, raw_payload=payload))
    if case == "revoked":
        writer.upsert_trade_event(void(event))
    from src.application.futu_position_book import evidence_digest

    bound = {**BOOK, "physical_account_ref": evidence_digest(["futu", "REAL", "fixture"])}
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [bound],
             "custody_observations": [snapshot(**bound, positions=[position(2 * size + 50, 96)]),
                 snapshot(**bound, kind="cash", snapshot_id="first", observed_at_ms=START + DAY,
                          balance_boundary="after_events", resource_verified=True, free_excludes_reserved=True, free_cash="15000")],
             "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": name,
                                           "delivery_shares_per_contract": size} for name in lots],
             "supplemental_fx_rates": [spot(START + d * DAY, 7, f"rate-{d}") for d in (1, 2, 4, 30)],
             "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True,
                 "covered_kinds": ["dividend"], "status": "completeness_proven", "start_at_ms": START,
                 "end_exclusive_at_ms": END + 1}]}
    result = report(writer, facts, eval_view="cycle")
    home, = result["homepage"]
    behavior, earnings = home["behavior"], home["earnings"]
    assert behavior["unverified_execution_lots"] == 0
    writer.upsert_trade_event(option("later", "open", 5, price="1", symbol="OTHER"))
    facts["custody_observations"].append(snapshot(**bound, kind="cash", snapshot_id="later", observed_at_ms=START + 5 * DAY,
        balance_boundary="after_events", resource_verified=True, free_excludes_reserved=True, free_cash="9500"))
    later, = report(writer, facts, eval_view="collateral", eval_symbol="OTHER")["detail"]["rows"]
    if case in {"valid", "adjusted", "legacy", "legacy_fee"}:
        assert later["opening"] == "sufficient"
        assert home["risk"]["collateral"]["opening"]["sufficient"] == 1
        inventory = result["accounting"]["contributions"]["assigned_stock"]["lots"]
        assert [r["shares_opened"] for r in inventory] == [size, size]
        expected = 2 * size - Decimal(source["fees"])
        assert val(behavior, "net_pnl") == val(earnings, "net_pnl") == 400 + expected
        assert val(earnings, "net_pnl_cny") == 7 * (400 + expected)
        assert val(behavior["components"]["stock"], "net_pnl") == expected
        if case.startswith("legacy"):
            stored = [r["raw_payload"]["stock_settlement"] for r in writer.list_trade_events() if r["event_type"] == "assignment"]
            assert stored == [source, source]
        return
    assert later["opening"] == "unknown"
    assert not result["accounting"]["contributions"]["assigned_stock"]["lots"]
    assert behavior["net_pnl"]["value"] is earnings["net_pnl"]["value"] is None
    assert val(behavior, "known_subtotal") == val(earnings, "verified_subtotal") == (200 if case == "revoked" else 400)
    assert home["trade_quality"]["pending_n"] == (1 if case == "revoked" else 2)
    assert not home["trade_quality"]["closed_n"]


@pytest.mark.parametrize("terminal", ["expiry", "assignment", "exercise"])
def test_lifecycle_writer_child_counts_and_whole_fifo_evidence(tmp_path, monkeypatch, terminal):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    kind, side = ("call", "long") if terminal == "exercise" else ("put", "short")
    for day, key in enumerate(("first", "second"), 1):
        writer.upsert_trade_event(option(key, "open", day, price="2", expiration="2026-01-16", option_type=kind, side=side))
    writer.replace_position_lots(project_trade_event_log(writer.list_trade_events()).lots)
    selector = LotCloseSelector.from_values(broker="富途", account="lx", symbol="SYNTH", option_type=kind,
        position_side=side, strike=95., expiration_ymd="2026-01-16", contracts_to_close=2)
    args = dict(close_target_resolution=resolve_fifo_close_targets(writer, selector, source="synthetic"),
                contracts_to_close=2, event_time_ms=START + 16 * DAY, case_id="test", evidence_ids=["proof"])
    if terminal != "expiry":
        persist = persist_assignment_events if terminal == "assignment" else persist_exercise_events
        persist(writer, **args, stock_settlement={**settlement("buy", 200), "trade_time_ms": START + 17 * DAY})
    else:
        persist_expire_close_events(writer, **args)
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [BOOK],
             "custody_observations": [snapshot(positions=[position(price=96)])],
             "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True,
                 "covered_kinds": ["dividend"], "status": "completeness_proven", "start_at_ms": START,
                 "end_exclusive_at_ms": END + 1}]}
    repo = open_performance_query_repo(writer.db_path)
    frozen = repo.read_evaluation_inputs()
    children = [r for r in frozen["trade_events"] if r["event_type"] != "open"]
    assert [r["raw_payload"]["contracts"] for r in children] == [1, 1]
    assert all(r["raw_payload"]["close_target_resolution"]["contracts_to_close"] == 2 for r in children)
    monkeypatch.setattr(type(repo), "read_evaluation_inputs", lambda self, **scope: frozen)
    home, = report(writer, facts)["homepage"]
    if terminal == "exercise":
        # The official exercise event has no proof of an actual option fee.
        assert val(home["behavior"], "known_subtotal") == 200
        assert home["behavior"]["net_pnl"]["missing_reasons"] == ["actual_close_fee_missing"]
    else:
        assert val(home["behavior"], "net_pnl") == val(home["earnings"], "net_pnl") == (600 if terminal == "assignment" else 400)
    assert home["behavior"]["unverified_execution_lots"] == 0
    raw = children[0]["raw_payload"]
    for change in ({"contracts": 2}, {"qty": 1}, {"execution_input": {"quantity": 1}}, {"record_id": "other"}):
        children[0]["raw_payload"] = {**raw, **change}
        view = report(writer, facts)["homepage"][0]["behavior"]
        assert view["unverified_execution_lots"] == 2 and view["net_pnl"]["value"] is None
    children[0]["raw_payload"] = raw
    frozen["trade_events"].remove(children[1])
    view = report(writer, facts)["homepage"][0]["behavior"]
    assert view["unverified_execution_lots"] == 1 and view["net_pnl"]["value"] is None


@pytest.mark.parametrize("historical", [False, True])
def test_effective_fifo_targets_without_broker_keys_require_all_allocations(tmp_path, historical):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    for day, key in enumerate(("first", "second"), 1):
        opened = option(key, "open", day, price="2")
        writer.upsert_trade_event(opened)
    writer.replace_position_lots(project_trade_event_log(writer.list_trade_events()).lots)
    children = _canonical_close_events_for_storage(writer, option("sale", "close", 5, price="1", contracts=2))
    for n, child in enumerate(children):
        if historical:
            raw = {**child.raw_payload, "case_id": "same-case", "evidence_ids": ["settlement"]}
            raw.pop("fee_order_group_id")
            child = replace(child, event_id="expiry-" + str(n), event_type="expire_close", price=Decimal(0),
                            event_time_ms=child.event_time_ms + n, raw_payload=raw)
        writer.upsert_trade_event(child)
    key = OptionInstrumentKey.from_contract_key(opened.contract_key, currency="USD", multiplier=100)
    facts = {"schema_version": "performance_evaluation_evidence.v1", "supplemental_valuation_marks": [
        {**SCOPE, "fact_id": "end", "price_basis": "broker_book", "effective_at_ms": END, "price": "1.50",
         "instrument_key": key.instrument_key}]}
    view = report(writer, facts)["homepage"][0]["behavior"]
    assert val(view, "net_pnl") == (400 if historical else 200)
    writer.upsert_trade_event(void(child))
    result = report(writer, facts, eval_view="gaps")
    view = result["homepage"][0]["behavior"]
    assert view["unverified_execution_lots"] == 1 and view["net_pnl"]["value"] is None
    assert val(view, "known_subtotal") == 50
    assert "execution_allocation_unverified" in result["detail"]["rows"][0]["reasons"]


@pytest.mark.parametrize("flag", ["withdrawn", "revoked"])
def test_custody_withdrawn_or_revoked_acts_as_tombstone_and_blocks_same_revision_conflict(tmp_path, flag):
    writer, facts = two_batches(tmp_path)
    facts["custody_observations"] = [snapshot(positions=[position(250, 96)], **{flag: True})]
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 400

    # Higher-revision withdrawal/revocation shields earlier revision.
    facts["custody_observations"] = [
        snapshot(revision=1, positions=[position(250, 96)]),
        snapshot(revision=2, positions=[position(250, 96)], **{flag: True}),
    ]
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 400

    # Higher-revision minimal tombstone (omitting optional fields) shields earlier revision.
    minimal = {"account": "lx", "broker": "futu", "currency": "USD", "kind": "stock",
               "snapshot_id": "custody", "revision": 2, flag: True}
    facts["custody_observations"] = [snapshot(revision=1, positions=[position(250, 96)]), minimal]
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 400

    # Same-revision valid + full or minimal withdrawal marks instant disputed and blocks sibling snapshot.
    for tombstone in (snapshot(revision=2, positions=[position(250, 96)], **{flag: True}), minimal):
        rows = [snapshot(revision=2, positions=[position(250, 96)]), tombstone,
                snapshot(snapshot_id="sibling", positions=[position(250, 96)])]
        for _ in range(2):
            facts["custody_observations"] = list(rows)
            assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 400
            rows.reverse()

    # Sub-item withdrawal/revocation invalidates the stock book.
    facts["custody_observations"] = [snapshot(positions=[{**position(250, 96), flag: True}])]
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 400

    # Positive: rev=1 withdrawn superseded by rev=2 valid is accepted.
    facts["custody_observations"] = [
        snapshot(revision=1, positions=[position(250, 96)], **{flag: True}),
        snapshot(revision=2, positions=[position(250, 96)]),
    ]
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 600


@pytest.mark.parametrize("extra_case", [
    "second_price", "no_price", "rev_conflict", "malformed_empty", "malformed_dup", "same_supp_with_malformed",
])
def test_stock_valuation_conflict_stays_monotonic_under_additional_custody_books(tmp_path, extra_case):
    writer, facts = two_batches(tmp_path)
    supp_price = "97" if extra_case == "same_supp_with_malformed" else "96"
    facts["supplemental_valuation_marks"] = [{
        **SCOPE, "fact_id": "supp-end", "effective_at_ms": END,
        "instrument_key": StockInstrumentKey("SYNTH", "USD").instrument_key,
        "price_basis": "broker_book", "price": supp_price,
    }]
    c1 = snapshot(snapshot_id="c1", positions=[position(250, 97)])
    if extra_case == "second_price":
        rows = [c1, snapshot(snapshot_id="c2", positions=[position(250, 98)])]
    elif extra_case == "no_price":
        rows = [c1, snapshot(snapshot_id="c2", positions=[{"symbol": "SYNTH", "position_side": "long", "total_shares": 250}])]
    elif extra_case == "rev_conflict":
        rows = [c1, snapshot(snapshot_id="c2", positions=[position(250, 97)]),
                snapshot(snapshot_id="c2", positions=[position(250, 98)])]
    elif extra_case == "malformed_empty":
        rows = [snapshot(snapshot_id="c1", positions=[position(250, 97), {}])]
    elif extra_case == "malformed_dup":
        rows = [snapshot(snapshot_id="c1", positions=[position(250, 97), position(250, 98)])]
    else:
        rows = [c1, snapshot(snapshot_id="c2", positions=[position(250, 98), {}])]
    for _ in range(2):
        facts["custody_observations"] = list(rows)
        view = report(writer, facts)["homepage"][0]["behavior"]
        assert val(view, "known_subtotal") == 400
        assert view["gap_counts"]["valuation_fact_conflict"] == 2
        rows.reverse()

    # Positive: pure valid holdings-only book without price still allows independent supplemental mark.
    facts["custody_observations"] = [snapshot(snapshot_id="only-holdings",
                                              positions=[{"symbol": "SYNTH", "position_side": "long", "total_shares": 250}])]
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == (
        800 if supp_price == "97" else 600)


def test_two_conflicting_custody_prices_report_conflict_with_matching_or_absent_supplemental(tmp_path):
    writer, facts = two_batches(tmp_path)
    facts["custody_observations"] = [
        snapshot(snapshot_id="c1", positions=[position(250, 97)]),
        snapshot(snapshot_id="c2", positions=[position(250, 98)]),
    ]
    no_supp = report(writer, facts)["homepage"][0]["behavior"]
    assert val(no_supp, "known_subtotal") == 400 and no_supp["gap_counts"]["valuation_fact_conflict"] == 2
    facts["supplemental_valuation_marks"] = [{
        **SCOPE, "fact_id": "supp-97", "effective_at_ms": END,
        "instrument_key": StockInstrumentKey("SYNTH", "USD").instrument_key,
        "price_basis": "broker_book", "price": "97",
    }]
    with_supp = report(writer, facts)["homepage"][0]["behavior"]
    assert val(with_supp, "known_subtotal") == 400 and with_supp["gap_counts"]["valuation_fact_conflict"] == 2
    # Custody(97) + custody(no-price) without supplemental remains unpriced.
    facts.pop("supplemental_valuation_marks")
    facts["custody_observations"][1] = snapshot(
        snapshot_id="c2", positions=[{"symbol": "SYNTH", "position_side": "long", "total_shares": 250}])
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 400


@pytest.mark.parametrize("bad_sibling", [
    {}, "not-a-dict", {"symbol": "  "},
    {"symbol": "OTHER", "position_side": "short", "total_shares": 10},
    {"symbol": "OTHER", "position_side": "long", "total_shares": -1},
    {"symbol": "OTHER", "currency": "HKD", "position_side": "long", "total_shares": 10},
])
def test_malformed_stock_position_subitem_rejects_whole_book_and_blocks_sibling_valuation(tmp_path, bad_sibling):
    writer, facts = two_batches(tmp_path)
    bad = snapshot(snapshot_id="malformed", positions=[position(250, 96), bad_sibling])
    facts["custody_observations"] = [bad]
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 400
    facts["custody_observations"] = [snapshot(snapshot_id="valid", positions=[position(250, 96)]), bad]
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 400


def test_valid_unpriced_other_symbol_still_allows_valid_target_symbol_valuation(tmp_path):
    writer, facts = two_batches(tmp_path)
    facts["custody_observations"] = [snapshot(positions=[
        position(250, 96),
        {"symbol": "OTHER", "position_side": "long", "total_shares": 10},
    ])]
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 600
