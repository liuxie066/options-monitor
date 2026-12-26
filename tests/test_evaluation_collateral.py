"""Contract obligations and proof bounds via the read-only evaluation entry point."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
from domain.domain.lifecycle_allocation import allocate_stock_settlement
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.trade_execution import EXECUTION_INPUT_VERSION, execution_identity_from_input, normalize_execution_input
from src.application.bot.control import manual_trade_operations
from src.application.ledger.commands import record_lifecycle_assignment, record_lifecycle_exercise
from src.application.ledger.queries import project_trade_event_log
from src.application.ledger.read_only_evidence import open_performance_query_repo
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.performance.evaluation_collateral import NA, SHORT, SUFFICIENT, UNKNOWN
from test_evaluation_behavior import BOOK, position, snapshot, two_batches, void
from test_evaluation_inventory_proof import direct_sale, entitlement, settlement, spot
from test_evaluation_phase1 import DAY, END, SCOPE, START, TradeEvent, option, report, val


def when(day):
    return START + DAY * day


def cash(day, free, total=None, **extra):
    return snapshot(kind="cash", snapshot_id=f"cash-{day}", observed_at_ms=when(day),
                    balance_boundary="after_events", free_cash=free, total_cash=total,
                    total_verified=total is not None, resource_verified=True, free_excludes_reserved=True,
                    positions=[], **extra)


def stock(day, free, total, **extra):
    item = {**position(total), "resource_verified": True, "free_excludes_reserved": True,
            "total_verified": True, "free_shares": free, **extra}
    return snapshot(snapshot_id=f"stock-{day}", observed_at_ms=when(day), positions=[item],
                    balance_boundary="after_events")


def lock(name, units):
    return {"open_event_id": name, "contracts": 1, "amount": units, "evidence_refs": ["reserved"]}


def evaluate(tmp_path, events, observations, *, terms=(), **filters):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    for event in events:
        writer.upsert_trade_event(event)
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "physical_account_bindings": [BOOK], "custody_observations": observations,
             "settlement_confirmations": list(terms)}
    result = report(writer, facts, eval_view="collateral", **filters)
    return {r["open_event_id"]: r for r in result["detail"]["rows"]}


def test_no_direction_claims_strategy_or_proves_lifetime_collateral(tmp_path):
    events = [option("p", "open", 1, strategy=None), option("call", "open", 1, option_type="call", strategy=None),
              option("buyer", "open", 1, option_type="call", symbol="BUY", side="long")]
    observations = [cash(1, 9500), stock(1, 100, 100), cash(4, 2300, 2300), cash(6, 10000),
                    cash(32, 0, 0), stock(8, 100, 100)]
    rows = evaluate(tmp_path, events, observations)
    put, call, bought = (rows[name] for name in ("p", "call", "buyer"))
    assert put["opening"] == call["opening"] == SUFFICIENT
    assert (put["lifetime"], call["lifetime"], bought["lifetime"]) == (SHORT, UNKNOWN, NA)
    assert (put["first_observed_at_ms"], put["last_observed_at_ms"]) == (when(1), when(6))
    assert (put["observation_count"], put["sufficient_count"], put["insufficient_count"]) == (3, 2, 1)
    assert bought["opening"] == NA and bought["observation_count"] == 0
    assert not {"free_cash", "total_shares", "physical_account_ref", "reservations"} & put.keys()


@pytest.mark.parametrize("proof, expected", [
    (cash(1, 0, 0), SHORT), (cash(1, 9400), UNKNOWN), (cash(1, 9400, 9600), UNKNOWN),
    (cash(1, 9500), SUFFICIENT), (cash(1, 9500, 9400), UNKNOWN),
    ({**cash(1, 9000, 9300), "free_excludes_reserved": False}, UNKNOWN),
    ({**cash(1, 9500), "account": "sy"}, UNKNOWN), ({**cash(1, 9500), "currency": "HKD"}, UNKNOWN),
    ({**cash(1, 9500), "balance_boundary": "before_events"}, UNKNOWN),
    ({**cash(1, 9500), "observed_at_ms": when(1) + 1}, UNKNOWN),
    (cash(1, 9500, 9500, reservations=[lock("p", 9500)]), UNKNOWN),
    (cash(1, 0, 9500, reservations=[lock("p", 9500)]), SUFFICIENT),
])
def test_exact_opening_and_cash_lower_upper_bounds(tmp_path, proof, expected):
    row = evaluate(tmp_path, [option("p", "open", 1)], [proof])["p"]
    assert row["opening"] == expected
    assert row["lifetime"] == (SHORT if expected == SHORT else UNKNOWN)


def test_dedicated_cash_is_not_interchangeable_or_counted_twice(tmp_path):
    events = [option("a", "open", 1, strike="50"), option("b", "open", 1, strike="50", symbol="OTHER")]
    proof = cash(1, 3000, 10000, reservations=[lock("a", 7000)])
    rows = evaluate(tmp_path, events, [proof, proof])
    assert rows["a"]["opening"] == SUFFICIENT and rows["a"]["observation_count"] == 1
    assert rows["b"]["opening"] == SHORT
    ambiguous = evaluate(tmp_path / "ambiguous", events, [cash(1, 6000, 6000)])
    assert all(r["opening"] == UNKNOWN for r in ambiguous.values())
    assert evaluate(tmp_path / "filtered", events, [cash(1, 6000, 6000)],
                    eval_symbol="OTHER")["b"]["opening"] == UNKNOWN


def test_locked_shares_can_cover_short_call_with_zero_sellable_and_active_shares_are_allowed(tmp_path):
    events = [option("c", "open", 1, option_type="call")]
    for idx, (item, expected) in enumerate(((stock(1, 0, 100, reservations=[lock("c", 100)]), SUFFICIENT),
                                           (stock(1, 0, 100), UNKNOWN), (stock(1, 0, 50), SHORT),
                                           (stock(1, 100, 250), SUFFICIENT))):
        assert evaluate(tmp_path / str(idx), events, [item])["c"]["opening"] == expected


def test_only_verified_continuity_proves_full_lifetime_including_partial_close(tmp_path):
    events = [option("p", "open", 1, contracts=2), option("one", "close", 2, target="p", price="1"),
              option("two", "close", 5, target="p", price="1")]
    exact = [cash(1, 19000, continuous_verified=True, valid_until_ms=when(2)),
             cash(2, 9500, continuous_verified=True, valid_until_ms=when(5))]
    row = evaluate(tmp_path, events, exact)["p"]
    assert row["opening"] == row["lifetime"] == SUFFICIENT and row["contracts_open"] == 0
    exact[0]["valid_until_ms"] -= 1
    assert evaluate(tmp_path / "shorter", events, exact)["p"]["lifetime"] == UNKNOWN


def test_conflicting_tick_does_not_erase_other_shortage_and_cannot_prove_an_opening(tmp_path):
    events = [option("p", "open", 1)]
    conflict = [cash(1, 0, 0), {**cash(1, 9500, 9500), "snapshot_id": "other"}]
    row = evaluate(tmp_path, events, conflict + [cash(2, 9000, 9000)])["p"]
    assert row["opening"] == UNKNOWN and row["lifetime"] == SHORT and row["insufficient_count"] == 1
    assert evaluate(tmp_path / "only", events, conflict)["p"]["lifetime"] == UNKNOWN
    interval = cash(1, 0, 0, continuous_verified=True, valid_until_ms=END)
    row = evaluate(tmp_path / "interval", events, [interval, conflict[1]])["p"]
    assert row["opening"] == UNKNOWN and row["lifetime"] == SHORT


@pytest.mark.parametrize("outside", [
    {"environment": "SIMULATE"}, {"physical_account_ref": "foreign"}, {"source": "quote"},
])
def test_disputed_books_outside_selected_physical_scope_are_not_observations(tmp_path, outside):
    writer, facts = two_batches(tmp_path)
    rows = facts["custody_observations"]
    rows.append(cash(1, 0, 0))
    for value in (98, 96):
        rows.extend([snapshot(snapshot_id="foreign-stock", positions=[position(price=value)], **outside),
                     {**cash(1, value * 1000), "snapshot_id": "foreign-cash", **outside}])
    for _ in range(2):
        result = report(writer, facts, eval_view="collateral")
        assert val(result["homepage"][0]["behavior"], "known_subtotal") == 200
        assert result["detail"]["rows"][0]["opening"] == SHORT
        rows.reverse()
    rows.extend([snapshot(revision=2, **outside), {**cash(1, 50000), "revision": 2, **outside}])
    result = report(writer, facts, eval_view="collateral")
    assert val(result["homepage"][0]["behavior"], "known_subtotal") == 400
    assert result["detail"]["rows"][0]["opening"] == UNKNOWN


@pytest.mark.parametrize("day", [1, 4])
def test_conflicting_latest_revision_blocks_overlapping_interval(tmp_path, day):
    events = [option("p", "open", 1)]
    good = {**cash(1, 9500, 9500, continuous_verified=True, valid_until_ms=END), "snapshot_id": "base"}
    proofs = [good, cash(day, 0, 0), cash(day, 9500, 9500)]
    row = evaluate(tmp_path, events, proofs)["p"]
    assert row["opening"] == (UNKNOWN if day == 1 else SUFFICIENT)
    assert row["lifetime"] == UNKNOWN and row["last_observed_at_ms"] == when(day)
    assert evaluate(tmp_path / "reverse", events, proofs[::-1])["p"] == row
    proofs.append({**cash(day, 9500, 9500), "revision": 2})
    assert evaluate(tmp_path / "fixed", events, proofs)["p"]["lifetime"] == SUFFICIENT


@pytest.mark.parametrize("accounts", [("lx",), ("lx", "sy")])
def test_binding_conflict_does_not_depend_on_account_filter(tmp_path, accounts):
    writer, facts = two_batches(tmp_path)
    facts["physical_account_bindings"].append({**BOOK, "account": "sy"})
    facts["custody_observations"].append(cash(1, 19000, 19000))
    result = report(writer, facts, accounts=accounts, eval_view="collateral")
    assert result["detail"]["rows"][0]["opening"] == UNKNOWN
    assert val(result["homepage"][0]["behavior"], "known_subtotal") == 400
    assert result["scope"]["accounts"] == list(accounts)
    facts["physical_account_bindings"][1]["environment"] = "SIMULATE"
    result = report(writer, facts, accounts=accounts, eval_view="collateral")
    assert result["detail"]["rows"][0]["opening"] == SUFFICIENT
    assert val(result["homepage"][0]["behavior"], "known_subtotal") == 200


@pytest.mark.parametrize("is_put", [True, False])
def test_window_start_does_not_release_a_prior_delivery_early(tmp_path, is_put):
    side = "buy" if is_put else "sell"
    params = {} if is_put else {"option_type": "call", "strike": "100"}
    deferred = {**settlement(side), "trade_time_ms": when(2)}
    events = [option("prior", "open", -6, **params),
              option("deliver", "assignment", -3, settlement=deferred, target="prior", **params),
              option("next", "open", 1, **params)]
    observations = [cash(t, 9500, 9500) if is_put else stock(t, 100, 100) for t in (1, 2)]
    rows = evaluate(tmp_path, events, observations)
    assert rows["next"]["opening"] == UNKNOWN and rows["next"]["sufficient_count"] == 1
    assert rows["prior"]["last_observed_at_ms"] == when(1)
    events[1] = option("deliver", "assignment", -3, settlement=settlement(side), target="prior", **params)
    later = evaluate(tmp_path / "uncertain", events, observations)
    assert later["next"]["opening"] == UNKNOWN and not later["next"]["sufficient_count"]
    alone = [cash(1, 100, 100) if is_put else stock(1, 1, 1)]
    shortage = evaluate(tmp_path / "ceiling", events, alone)
    assert shortage["next"]["opening"] == SHORT
    assert shortage["prior"]["lifetime"] == UNKNOWN


def test_contract_size_and_conflicting_claims_or_missing_release(tmp_path):
    opened = replace(option("c", "open", 1, option_type="call"), multiplier=500)
    events = [opened]
    assert evaluate(tmp_path, events, [stock(1, 200, 200)])["c"]["opening"] == SHORT
    terms = [{**BOOK, "kind": "contract_terms", "source_trade_event_id": "c",
              "delivery_shares_per_contract": n} for n in (100, 500)]
    assert evaluate(tmp_path / "conflict", events, [stock(1, 200, 200)], terms=terms)["c"]["opening"] == UNKNOWN


def test_only_current_units_at_risk_after_rolling_and_release(tmp_path):
    events = [option("carry", "open", -1), option("exit", "close", 1, price="1", target="carry"),
              option("next", "open", 1, contracts=2)]
    rows = evaluate(tmp_path, events, [cash(1, 19000, 19000, continuous_verified=True, valid_until_ms=END)])
    assert rows["carry"]["observation_count"] == 0 and rows["carry"]["lifetime"] == UNKNOWN
    assert rows["next"]["opening"] == rows["next"]["lifetime"] == SUFFICIENT


def test_duplicate_close_cannot_release_two_obligations(tmp_path, monkeypatch):
    from src.application.futu_position_book import evidence_digest

    ref = evidence_digest(["futu", "REAL", "fixture"])
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    for day, key in enumerate(("first", "second"), 1):
        writer.upsert_trade_event(option(key, "open", day, price="2"))
        event = option("close-" + key, "close", 4, target=key, price="1")
        writer.upsert_trade_event(replace(event, raw_payload={**event.raw_payload, "source_deal_id": key,
                                                             "qty": 1, "futu_account_id": "fixture"}))
    writer.upsert_trade_event(option("next", "open", 5, symbol="OTHER", price="1"))
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "physical_account_bindings": [dict(BOOK, physical_account_ref=ref)],
             "custody_observations": [cash(5, 9500, 9500, continuous_verified=True, valid_until_ms=END,
                                           physical_account_ref=ref)]}
    repo = open_performance_query_repo(writer.db_path)
    snapshot = repo.read_evaluation_inputs()
    monkeypatch.setattr(type(repo), "read_evaluation_inputs", lambda self, **scope: snapshot)

    def risk():
        result = report(writer, facts, eval_view="collateral", eval_symbol="OTHER")
        row, = result["detail"]["rows"]
        return result["homepage"][0]["behavior"]["unverified_execution_lots"], row["opening"], row["lifetime"]

    assert risk() == (0, SUFFICIENT, SUFFICIENT)
    second = next(row for row in snapshot["trade_events"] if row["event_id"] == "close-second")
    second["raw_payload"]["source_deal_id"] = "first"
    assert risk() == (2, UNKNOWN, UNKNOWN)
    facts["custody_observations"] = [cash(5, 1, 1, physical_account_ref=ref)]
    assert risk() == (2, SHORT, SHORT)


@pytest.mark.parametrize("source", ["opening", "receipt", "conflict"])
def test_delivery_terms_apply_to_the_whole_obligation_and_actual_release(tmp_path, source):
    events = [option("opening", "open", 1, price="1"),
              option("receipt", "assignment", 4, target="opening",
                     settlement={**settlement("buy", 150), "trade_time_ms": when(5)}),
              option("next", "open", 6, symbol="OTHER", price="1")]
    term = {**BOOK, "kind": "contract_terms", "delivery_shares_per_contract": 150}
    terms = [{**term, "source_trade_event_id": source if source != "conflict" else "receipt"}]
    if source == "conflict":
        terms.append({**term, "source_trade_event_id": "opening", "delivery_shares_per_contract": 100})
    rows = evaluate(tmp_path, events, [cash(1, 10000, 10000), cash(6, 9500, 9500)], terms=terms)
    assert rows["opening"]["opening"] == (UNKNOWN if source == "conflict" else SHORT)
    assert rows["next"]["opening"] == (UNKNOWN if source == "conflict" else SUFFICIENT)


@pytest.mark.parametrize("adjustment", [False, True])
def test_unresolved_change_of_physical_units_cannot_prove_opening(tmp_path, adjustment):
    receipt = option("receipt", "assignment", 4, target="p",
                     settlement={**settlement("buy", 150), "trade_time_ms": when(5)})
    terms = []
    if adjustment:
        receipt = replace(receipt, raw_payload={**receipt.raw_payload, "contract_adjustment_evidence": ["adjusted"]})
        terms = [{**BOOK, "kind": "contract_terms", "source_trade_event_id": "receipt",
                  "delivery_shares_per_contract": 150}]
    events = [option("p", "open", 1), receipt, option("next", "open", 6, symbol="OTHER")]
    rows = evaluate(tmp_path, events, [cash(1, 10000, 10000), cash(6, 9500, 9500)], terms=terms)
    assert rows["p"]["opening"] == UNKNOWN
    assert rows["next"]["opening"] == (SUFFICIENT if adjustment else UNKNOWN)


@pytest.mark.parametrize("put", [True, False])
def test_uncertain_release_preserves_remaining_quantity_and_independent_ceiling(tmp_path, put):
    params = {} if put else {"option_type": "call", "strike": "100"}
    events = [option("p", "open", 1, contracts=2, **params), option("a", "assignment", 4, target="p",
              settlement=settlement("buy" if put else "sell"), **params)]
    observation = cash if put else stock
    row = evaluate(tmp_path, events, [observation(6, 0, 0)])["p"]
    assert (row["contracts_open"], row["insufficient_count"], row["lifetime"]) == (1, 1, SHORT)
    ample = evaluate(tmp_path / "ample", events, [observation(6, 20000, 20000)])["p"]
    assert not ample["sufficient_count"] and ample["lifetime"] == UNKNOWN
    events.append(option("b", "assignment", 5, target="p", settlement=settlement("buy" if put else "sell"), **params))
    events.append(option("next", "open", 6, **params))
    proof = observation(6, 0, 10, reservations=[lock("p", 10)])
    rows = evaluate(tmp_path / "lock", events, [proof])
    assert rows["p"]["lifetime"] == UNKNOWN
    assert rows["next"]["opening"] == rows["next"]["lifetime"] == SHORT


@pytest.mark.parametrize("other_currency", [False, True])
def test_outstanding_delivery_keeps_its_own_currency_visible_without_pnl(tmp_path, other_currency):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    params = dict(option_type="call", strike="100", expiration="2025-12-29")
    writer.upsert_trade_event(option("prior", "open", -6, price="1", **params))
    writer.upsert_trade_event(option("x", "assignment", -3, target="prior",
        settlement={**settlement("sell"), "trade_time_ms": when(2)}, **params))
    if other_currency:
        writer.upsert_trade_event(option("other", "open", 1, symbol="00700", currency="HKD", price="2"))
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [BOOK],
             "custody_observations": [stock(1, 0, 0)]}
    result = report(writer, facts, period=EvaluationWindow("statement", START, when(2)), accounts=("lx",))
    assert result["quality"]["strategy_coverage"]["value"] == (1 if other_currency else None)
    assert len(result["homepage"]) == 1 + int(other_currency)
    view = result["homepage"][-1]
    assert view["currency"] == "USD" and view["collateral_only"] and not view["physical_accounts"]
    assert view["risk"]["collateral"]["lifetime"][SHORT] == 1
    assert view["behavior"]["lots"] == 0 and view["behavior"]["known_subtotal"]["value"] is None
    assert view["earnings"]["net_pnl"]["value"] is view["risk"]["sharpe"]["value"] is None


def delivery_fixture(tmp_path, shares=250):
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [BOOK],
             "custody_observations": [snapshot(positions=[position(shares, 96)])],
             "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True,
                 "covered_kinds": ["dividend"], "status": "completeness_proven", "start_at_ms": START,
                 "end_exclusive_at_ms": END + 1}]}
    return writer, facts


def next_opening(writer, facts, at):
    writer.upsert_trade_event(replace(option("later", "open", 19, price="1", symbol="OTHER"), event_time_ms=at))
    facts["custody_observations"].append({**cash(19, 9500, 9500), **facts["physical_account_bindings"][0],
                                         "observed_at_ms": at})
    row, = report(writer, facts, eval_view="collateral", eval_symbol="OTHER")["detail"]["rows"]
    return row["opening"]


def two_fifo_openings(writer, exercise=False):
    side, kind = ("long", "call") if exercise else ("short", "put")
    for day, key in enumerate(("p", "q"), 1):
        writer.upsert_trade_event(option(key, "open", day, price="2", expiration="2026-01-16", option_type=kind, side=side))
    writer.replace_position_lots(project_trade_event_log(writer.list_trade_events()).lots)
    return dict(broker="富途", account="lx", symbol="SYNTH", option_type=kind, position_side=side,
                strike=95., expiration_ymd="2026-01-16", contracts_to_close=2, event_time_ms=when(16))


@pytest.mark.parametrize("change", ["none", "revoked", "other_request", "invalid_marker"])
def test_bot_expiry_uses_one_proven_operation_for_all_targets(tmp_path, monkeypatch, change):
    writer, facts = delivery_fixture(tmp_path)
    payload = dict(operation_type="manual_expiry", request_id="test-operation",
                   arguments={**two_fifo_openings(writer), "close_reason": "expired_unassigned"})
    monkeypatch.setattr(manual_trade_operations, "_open_repo_for_payload", lambda *a, **kw: (None, writer, {}))
    assert len(manual_trade_operations._preview_operation(payload)["operations"]) == 2
    manual_trade_operations._apply_operation(payload)
    children = [r for r in writer.list_trade_events() if r["event_type"] == "expire_close"]
    assert len(children) == 2 and all(not r["raw_payload"]["case_id"] for r in children)
    if change == "revoked":
        writer.upsert_trade_event(replace(void(TradeEvent.from_dict(children[1])), event_time_ms=when(17)))
    elif change != "none":
        frozen = open_performance_query_repo(writer.db_path).read_evaluation_inputs()
        for row in frozen["trade_events"]:
            if row["event_type"] == "expire_close" and (change == "invalid_marker" or row["target_lot_id"] == "q"):
                row["raw_payload"]["evidence_ids"] = ["manual-operation:other:" + ("f" * 64 if change == "other_request" else "xyz")]
        monkeypatch.setattr(type(open_performance_query_repo(writer.db_path)), "read_evaluation_inputs", lambda self, **scope: frozen)
    home, = report(writer, facts)["homepage"]
    if change == "none":
        assert val(home["behavior"], "net_pnl") == val(home["earnings"], "net_pnl") == 400
        assert home["trade_quality"]["closed_n"] == 2
        assert next_opening(writer, facts, when(19)) == SUFFICIENT
    else:
        assert home["behavior"]["unverified_execution_lots"] == (1 if change == "revoked" else 2)
        assert home["behavior"]["net_pnl"]["value"] is None and not home["trade_quality"]["closed_n"]


@pytest.mark.parametrize("exercise", [False, True])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_one_physical_receipt_with_ordered_lifecycle_writes(tmp_path, offset, exercise):
    writer, facts = delivery_fixture(tmp_path)
    args = two_fifo_openings(writer, exercise)
    write = record_lifecycle_exercise if exercise else record_lifecycle_assignment
    write(writer, **args, case_id="fifo", evidence_ids=["proof"], stock_settlement={
        **settlement("buy", 200), "source_event_id": "receipt", "event_time_ms": when(16) + offset})
    before = writer.list_trade_events()
    assert [r["event_time_ms"] - when(16) for r in before if r["event_type"] != "open"] == [0, 1]
    result = report(writer, facts)
    assert writer.list_trade_events() == before
    inventory = result["accounting"]["contributions"]["assigned_stock"]["lots"]
    assert [r["assigned_at_ms"] for r in inventory] == ([] if offset < 0 else [when(16) + offset] * 2)
    behavior = result["homepage"][0]["behavior"]
    if offset < 0:
        assert "assigned_stock_delivery_unverified" in behavior["net_pnl"]["missing_reasons"]
    elif exercise:
        assert val(behavior, "known_subtotal") == 200
        assert behavior["net_pnl"]["missing_reasons"] == ["actual_close_fee_missing"]
    else:
        assert val(behavior, "net_pnl") == 600
    if not exercise:
        assert next_opening(writer, facts, when(16) + 1) == (UNKNOWN if offset < 0 else SUFFICIENT)


def test_cash_observed_inside_writer_ordering_interval_is_inconclusive(tmp_path):
    writer, facts = delivery_fixture(tmp_path)
    record_lifecycle_assignment(writer, **two_fifo_openings(writer), case_id="fifo", evidence_ids=["proof"],
        stock_settlement={**settlement("buy", 200), "event_time_ms": when(16)})
    start = when(16) + 1
    facts["custody_observations"].append(snapshot(snapshot_id="opening", positions=[position(250, 97)], observed_at_ms=start))
    result = report(writer, facts, period=EvaluationWindow("statement", start, END))
    inventory = result["accounting"]["contributions"]["assigned_stock"]["lots"]
    assert [val(r, "opening_signed_value") for r in inventory] == [9700, 9700]
    assert [val(r, "period_stock_pnl") for r in inventory] == [-100, -100]
    assert next_opening(writer, facts, when(16)) == UNKNOWN


def opening_with_owner(opened, owner, environment="REAL"):
    execution = normalize_execution_input({"schema_version": EXECUTION_INPUT_VERSION,
        "broker_account_ref": {"broker_account_id": "fixture-" + owner, "broker_id": "futu",
            "external_account_id": owner, "account_label": "lx", "environment": environment},
        "instrument_ref": {"asset_type": "option", "symbol": "SYNTH", "option_type": "put", "market": "US",
            "strike": 95, "expiration_ymd": opened.contract_key.expiration_ymd, "currency": "USD", "multiplier": 100},
        "external_id_namespace": "futu.deal", "external_execution_id": "trade-" + opened.event_id,
        "external_order_namespace": "futu.order", "external_order_id": "order-" + opened.event_id, "side": "sell",
        "quantity": int(opened.contracts), "price": "2", "position_effect": "open", "currency": "USD",
        "occurred_at_utc": datetime.fromtimestamp(opened.event_time_ms / 1000, timezone.utc).isoformat()})
    assert not execution["errors"] and execution_identity_from_input(execution)
    return replace(opened, raw_payload={**opened.raw_payload, "execution_input": execution,
                                        "execution_id": execution_identity_from_input(execution)})


def split_receipt(writer, legacy, *, source_fields=None, other_owner=None, fee="0"):
    source = {**settlement("buy", 300), "source_event_id": "one-fill", "trade_time_ms": when(4), "fees": fee,
              "fee_provenance": {"basis": "actual", "amount": fee, "source": "synthetic"}, **(source_fields or {})}
    targets = [(1, "p"), (2, "q")]
    parts = allocate_stock_settlement(source, [{"target_lot_id": key, "contracts_allocated": n, "multiplier": 100}
                                                for n, key in targets])
    for n, key in targets:
        opened = option(key, "open", n, price="2", contracts=n)
        if other_owner:
            opened = opening_with_owner(opened, *(("1001", "REAL") if n == 1 else other_owner))
        writer.upsert_trade_event(opened)
        row = option("x-" + key, "assignment", 3, target=key, contracts=n, settlement=source if legacy else parts[key])
        raw = {**row.raw_payload, "case_id": "case", "evidence_id": "proof", "target_lot_id": key}
        if not legacy:
            raw["stock_settlement_source"] = source
        writer.upsert_trade_event(replace(row, raw_payload=raw))


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize(("owner", "fields", "shares"), [
    (("1001", "REAL"), {}, [100, 200]), (("2002", "REAL"), {}, []),
    (("1001", "SIMULATE"), {}, []), (("2002", "REAL"), {"futu_account_id": "1001"}, [100]),
    (("1001", "REAL"), {"stock_qty": 125}, []),
])
def test_one_receipt_requires_consistent_identity_and_whole_quantity(tmp_path, legacy, owner, fields, shares):
    writer, facts = delivery_fixture(tmp_path, 350)
    from test_evaluation_attribution_evidence import BOUND
    facts["physical_account_bindings"] = [BOUND]
    facts["custody_observations"][0].update(BOUND)
    split_receipt(writer, legacy, source_fields=fields, other_owner=owner)
    result = report(writer, facts)
    inventory = result["accounting"]["contributions"]["assigned_stock"]["lots"]
    assert sorted(row["shares_opened"] for row in inventory) == shares
    home, = result["homepage"]
    admitted = 600 if owner == ("1001", "REAL") else 200
    assert val(home["behavior"], "known_subtotal") == val(home["earnings"], "verified_subtotal") == admitted + sum(shares)
    assert home["behavior"]["unverified_execution_lots"] == int(admitted != 600)
    assert (home["behavior"]["net_pnl"]["value"] is not None) == (len(shares) == 2)
    assert next_opening(writer, facts, when(7)) == (SUFFICIENT if len(shares) == 2 else UNKNOWN)


@pytest.mark.parametrize(("fields", "valid"), [
    ({"trade_time_ms": when(4)}, True),
    ({"event_time_ms": when(4), "trade_time_ms": when(4), "stock_side": "BUY", "stock_qty": 100,
      "stock_price": "95.00", "fee": "0.0"}, True),
    ({"event_time_ms": when(4), "trade_time_ms": when(8)}, False),
    ({"event_time_ms": when(8), "trade_time_ms": when(4)}, False),
    ({"event_time_ms": when(4), "trade_time_ms": when(2)}, False),
    ({"event_time_ms": when(4), "stock_side": "sell"}, False),
    ({"event_time_ms": when(4), "stock_price": "97"}, False),
    ({"event_time_ms": when(4), "stock_qty": 125}, False),
    ({"event_time_ms": when(4), "fee": 1}, False),
])
def test_conflicting_delivery_aliases_cannot_reach_stock_income_cycles_fx_or_release(tmp_path, fields, valid):
    writer, facts = delivery_fixture(tmp_path)
    writer.upsert_trade_event(option("p", "open", 1, price="2"))
    writer.upsert_trade_event(option("x", "assignment", 3, target="p", settlement={**settlement("buy"), **fields}))
    stock_id = assigned_stock_lot_id_for_event("x")
    facts["corporate_actions_and_income"].append({**entitlement(6), "stock_lot_id": stock_id})
    facts["supplemental_fx_rates"] = [spot(at, 8 if at == when(8) else 7, str(at))
        for at in (when(1), when(4), when(6) + 5000, when(8), when(12), END)]
    writer.upsert_assigned_stock_event(direct_sale(day=12, target_stock_lot_id=stock_id))
    home, = report(writer, facts, eval_view="cycle")["homepage"]
    assert val(home["behavior"], "known_subtotal") == (623 if valid else 200)
    assert home["trade_quality"]["closed_n"] == int(valid)
    if valid:
        assert val(home["earnings"], "net_pnl_cny") == 4361
    else:
        assert home["earnings"]["net_pnl_cny"]["value"] is home["behavior"]["net_pnl"]["value"] is None
    assert next_opening(writer, facts, when(5)) == (SUFFICIENT if valid else UNKNOWN)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("sales", [(), (100,), (200,), (100, 50), (100, 100)])
def test_partial_sales_retain_exact_residual_and_translate_each_cash_flow(tmp_path, legacy, sales):
    writer, facts = delivery_fixture(tmp_path, 350 - sum(sales))
    split_receipt(writer, legacy, fee="1.01")
    rates = {1: 6, 2: 6.5, 4: 7, 10: 7.2, 11: 7.3, 30: 7.1}
    facts["supplemental_fx_rates"] = [spot(when(day), rate, str(day)) for day, rate in rates.items()]
    native = Decimal("600") - Decimal("28501.01") + (300 - sum(sales)) * 96
    converted = Decimal("3800") - Decimal("28501.01") * 7 + (300 - sum(sales)) * 96 * Decimal("7.1")
    for day, count in enumerate(sales, 10):
        writer.upsert_assigned_stock_event(direct_sale(day=day, shares=count, stock_event_id=f"sale-{day}",
            target_stock_lot_id=assigned_stock_lot_id_for_event("x-q"), fees="1",
            fee_provenance={"basis": "actual", "amount": "1", "source": "synthetic"}))
        native += count * 99 - 1
        converted += (count * 99 - 1) * Decimal(str(rates[day]))
    result = report(writer, facts)
    home, = result["homepage"]
    assert val(home["behavior"], "net_pnl") == val(home["earnings"], "net_pnl") == native
    assert val(home["earnings"], "net_pnl_cny") == converted
    lot, = [row for row in result["accounting"]["contributions"]["assigned_stock"]["lots"]
            if row["source_assignment_event_id"] == "x-q"]
    if sales == (100,):
        assert val(lot, "period_realized_pnl") == Decimal("398.663333")
        assert val(lot, "period_stock_pnl") == Decimal("498.326667")
    if sum(sales) == 200:
        assert val(lot, "period_realized_pnl") == val(lot, "period_stock_pnl") == Decimal("799.326667") - len(sales)
    if sales == (100, 100):
        start = when(11)
        facts["custody_observations"].append(snapshot(snapshot_id="opening", positions=[position(250, 97)], observed_at_ms=start))
        later, = report(writer, facts, period=EvaluationWindow("statement", start, END))["homepage"]
        # 200 shares carried at 97, then 100 sold at 99 less 1 and 100 marked at 96.
        assert val(later["behavior"], "net_pnl") == 99
        assert val(later["earnings"], "net_pnl_cny") == (9899 - 19400) * Decimal("7.3") + 9600 * Decimal("7.1")


def test_partial_exercise_stock_sale_uses_residual_cost_for_the_same_fx_check(tmp_path):
    writer, facts = delivery_fixture(tmp_path, 80)
    params = dict(option_type="call", side="long", strategy=None)
    writer.upsert_trade_event(option("call", "open", 1, **params, price="2", fee="3"))
    receipt = {**settlement("buy"), "fees": "2.000001",
               "fee_provenance": {"basis": "actual", "amount": "2.000001", "source": "synthetic"}}
    writer.upsert_trade_event(option("exercise", "exercise", 3, **params, fee="1", target="call", settlement=receipt))
    writer.upsert_assigned_stock_event(direct_sale(day=6, shares=50, target_stock_lot_id=assigned_stock_lot_id_for_event("exercise")))
    facts["supplemental_fx_rates"] = [spot(when(i), 7, str(i)) for i in (1, 3, 6, 30)]
    result = report(writer, facts, eval_view="trade")
    stock_row, = [r for r in result["detail"]["rows"] if r["source_kind"] == "stock"]
    assert val(stock_row, "value") == Decimal("247.999999")
    assert val(stock_row, "cny") == Decimal("1735.999993")
    assert val(result["homepage"][0]["behavior"], "net_pnl") == Decimal("43.999999")


@pytest.mark.parametrize("flag", ["withdrawn", "revoked"])
def test_withdrawn_or_revoked_collateral_observations_are_rejected_and_tombstoned(tmp_path, flag):
    events = [option("p", "open", 1), option("c", "open", 1, option_type="call")]
    rows = evaluate(tmp_path / "single", events, [
        cash(1, 9500, 9500, **{flag: True}),
        {**stock(1, 100, 100), flag: True},
    ])
    assert rows["p"]["opening"] == rows["c"]["opening"] == UNKNOWN

    # Higher-revision tombstone shields rev=1.
    rows = evaluate(tmp_path / "tombstone", events, [
        cash(1, 9500, 9500, revision=1),
        cash(1, 9500, 9500, revision=2, **{flag: True}),
        {**stock(1, 100, 100), "revision": 1},
        {**stock(1, 100, 100), "revision": 2, flag: True},
    ])
    assert rows["p"]["opening"] == rows["c"]["opening"] == UNKNOWN

    # Same-revision valid + minimal withdrawal blocks overlapping valid snapshot.
    min_cash = {"account": "lx", "broker": "futu", "currency": "USD", "kind": "cash",
                "snapshot_id": "cash-1", "revision": 2, flag: True}
    rows = evaluate(tmp_path / "same-rev", [option("p", "open", 1)], [
        cash(1, 9500, 9500, revision=2), min_cash, {**cash(1, 9500, 9500), "snapshot_id": "sibling"},
    ])
    assert rows["p"]["opening"] == UNKNOWN

    # Positive: rev=1 withdrawn superseded by rev=2 valid is accepted.
    rows = evaluate(tmp_path / "recovered", [option("p", "open", 1)], [
        cash(1, 9500, 9500, revision=1, **{flag: True}),
        cash(1, 9500, 9500, revision=2),
    ])
    assert rows["p"]["opening"] == SUFFICIENT


@pytest.mark.parametrize("conflict", [
    {"trd_env": "SIMULATE"},
    {"environment": "SIMULATE"},
    {"futu_account_id": "acc-foreign"},
])
def test_simulate_or_foreign_expire_close_cannot_release_obligation_or_mask_zero_cash(tmp_path, conflict):
    from test_evaluation_attribution_evidence import BOUND

    writer = SQLiteOptionPositionsRepository(tmp_path / "expire.sqlite3")
    writer.upsert_trade_event(option("p", "open", 1, contracts=2, price="2"))
    exp = option("e", "expire_close", 3, target="p", contracts=1, price="0")
    writer.upsert_trade_event(replace(exp, raw_payload={**exp.raw_payload, **conflict}))
    facts = {
        "schema_version": "performance_evaluation_evidence.v1",
        "physical_account_bindings": [BOUND],
        "custody_observations": [
            {**cash(1, 19000, 19000, continuous_verified=True, valid_until_ms=when(3)), **BOUND, "snapshot_id": "c1"},
            {**cash(5, 0, 0), **BOUND, "snapshot_id": "c5"},
        ],
    }
    res = report(writer, facts, eval_view="collateral")
    beh = res["homepage"][0]["behavior"]
    assert beh["unverified_execution_lots"] == 1
    assert beh["known_subtotal"]["value"] is None
    col, = res["detail"]["rows"]
    assert col["lifetime"] == SHORT and col["insufficient_count"] == 1

    # Single-contract obligation with SIMULATE/foreign expire_close must not stay SUFFICIENT after day 3.
    w1 = SQLiteOptionPositionsRepository(tmp_path / "expire1.sqlite3")
    w1.upsert_trade_event(option("p", "open", 1, contracts=1, price="2"))
    e1 = option("e", "expire_close", 3, target="p", contracts=1, price="0")
    w1.upsert_trade_event(replace(e1, raw_payload={**e1.raw_payload, **conflict}))
    r1 = report(w1, facts, eval_view="collateral")
    assert r1["detail"]["rows"][0]["lifetime"] == UNKNOWN
    assert r1["homepage"][0]["behavior"]["unverified_execution_lots"] == 1


@pytest.mark.parametrize("kind", ["assignment", "exercise"])
@pytest.mark.parametrize("scope_mode", ["both", "receipt_only"])
@pytest.mark.parametrize("bad_meta", [
    {"trd_env": "SIMULATE"},
    {"trd_env": "real"},
    {"futu_account_id": "acc-foreign"},
    {"_trade_intake_source": {"trd_env": "SIMULATE"}},
])
def test_simulate_or_foreign_delivery_cannot_release_obligation_or_create_stock_lot(tmp_path, kind, scope_mode, bad_meta):
    from test_evaluation_attribution_evidence import BOUND

    writer = SQLiteOptionPositionsRepository(tmp_path / "delivery.sqlite3")
    params = dict(option_type="call", side="long", strike="100") if kind == "exercise" else {}
    writer.upsert_trade_event(option("p", "open", 1, price="2", **params))
    st = {**settlement("buy"), "price": "100" if kind == "exercise" else "95", "trade_time_ms": when(3), **bad_meta}
    term = option("t", kind, 3, target="p", settlement=st, **params)
    if scope_mode == "both":
        term = replace(term, raw_payload={**term.raw_payload, **bad_meta})
    writer.upsert_trade_event(term)
    facts = {
        "schema_version": "performance_evaluation_evidence.v1",
        "physical_account_bindings": [BOUND],
        "custody_observations": [
            {**cash(1, 9500, 9500, continuous_verified=True, valid_until_ms=when(3)), **BOUND, "snapshot_id": "c1"},
            {**cash(5, 0, 0), **BOUND, "snapshot_id": "c5"},
        ],
    }
    res = report(writer, facts, eval_view="collateral")
    assert not res["accounting"]["contributions"]["assigned_stock"]["lots"]
    beh = res["homepage"][0]["behavior"]
    assert beh["net_pnl"]["value"] is None
    if scope_mode == "both":
        assert beh["unverified_execution_lots"] == 1
    else:
        assert beh["unverified_execution_lots"] == 0
    if kind == "assignment":
        assert res["detail"]["rows"][0]["lifetime"] == UNKNOWN


def test_real_bound_expire_close_and_non_string_physical_ref_fail_closed(tmp_path):
    from test_evaluation_attribution_evidence import BOUND

    # Positive: REAL matching bound account releases obligation normally.
    w_ok = SQLiteOptionPositionsRepository(tmp_path / "ok.sqlite3")
    w_ok.upsert_trade_event(option("p", "open", 1, price="2"))
    exp_ok = option("e", "expire_close", 3, target="p", price="0")
    w_ok.upsert_trade_event(replace(exp_ok, raw_payload={**exp_ok.raw_payload, "futu_account_id": "1001", "trd_env": "REAL"}))
    facts = {
        "schema_version": "performance_evaluation_evidence.v1",
        "physical_account_bindings": [BOUND],
        "custody_observations": [
            {**cash(1, 9500, 9500, continuous_verified=True, valid_until_ms=when(3)), **BOUND, "snapshot_id": "c1"},
            {**cash(5, 0, 0), **BOUND, "snapshot_id": "c5"},
        ],
    }
    ok = report(w_ok, facts, eval_view="collateral")
    assert ok["detail"]["rows"][0]["lifetime"] == SUFFICIENT
    assert val(ok["homepage"][0]["behavior"], "net_pnl") == 200

    # Negative (P2-2): non-string physical_account_ref fails closed without TypeError.
    w_bad = SQLiteOptionPositionsRepository(tmp_path / "bad_ref.sqlite3")
    w_bad.upsert_trade_event(option("p", "open", 1, price="2"))
    asgn = option("a", "assignment", 3, target="p", settlement={**settlement("buy"), "trade_time_ms": when(3)})
    w_bad.upsert_trade_event(replace(asgn, raw_payload={**asgn.raw_payload, "physical_account_ref": ["bad"]}))
    bad = report(w_bad, facts, eval_view="collateral")
    assert bad["homepage"][0]["behavior"]["unverified_execution_lots"] == 1
    assert not bad["accounting"]["contributions"]["assigned_stock"]["lots"]
    assert bad["detail"]["rows"][0]["lifetime"] == UNKNOWN


@pytest.mark.parametrize("bad_sibling", [
    {}, "bad", {"symbol": " "},
    {"symbol": "OTHER", "position_side": "short", "total_shares": 10},
    {"symbol": "OTHER", "position_side": "long", "total_shares": -1},
    {"symbol": "OTHER", "position_side": "long", "total_shares": 10, "withdrawn": True},
])
def test_malformed_stock_book_rejects_and_blocks_overlapping_collateral(tmp_path, bad_sibling):
    good = {**position(100, 96), "resource_verified": True, "free_excludes_reserved": True,
            "total_verified": True, "free_shares": 100}
    malformed = snapshot(snapshot_id="bad-1", observed_at_ms=when(1), balance_boundary="after_events",
                         positions=[good, bad_sibling])
    events = [option("c", "open", 1, option_type="call")]
    assert evaluate(tmp_path / "alone", events, [malformed])["c"]["opening"] == UNKNOWN
    assert evaluate(tmp_path / "overlap", events, [stock(1, 100, 100), malformed])["c"]["opening"] == UNKNOWN


def test_collateral_preserves_zero_fractional_and_lower_bound_only_stock_proofs(tmp_path):
    events = [option("c", "open", 1, option_type="call")]
    # Zero total shares still proves SHORT.
    assert evaluate(tmp_path / "zero", events, [stock(1, 0, 0)])["c"]["opening"] == SHORT
    # Lower-bound-only (total_verified=False without total_shares) still proves SUFFICIENT.
    lower_only = snapshot(
        snapshot_id="lower-1", observed_at_ms=when(1), balance_boundary="after_events",
        positions=[{"symbol": "SYNTH", "position_side": "long", "resource_verified": True,
                    "free_excludes_reserved": True, "free_shares": 100}],
    )
    assert evaluate(tmp_path / "lower", events, [lower_only])["c"]["opening"] == SUFFICIENT
    # Non-native fractional total_shares with whole free_shares still proves SUFFICIENT.
    assert evaluate(tmp_path / "frac", events, [stock(1, 100, "100.5")])["c"]["opening"] == SUFFICIENT
