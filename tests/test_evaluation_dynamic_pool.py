"""The same canonical read-only service, with synthetic allocation evidence only."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import OptionInstrumentKey, StockInstrumentKey
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_evaluation_phase1 import DAY, END, START, WINDOW, SCOPE, example, option, report, val

PROOF = {"evidence_refs": ["synthetic-proof"]}


def bind(currency="USD", account="lx"):
    return {**SCOPE, "currency": currency, "account": account,
            "physical_account_ref": "synthetic-" + account, "environment": "REAL"}


def point(at, cash, *positions):
    return {**PROOF, "at_ms": at, "cash_total": str(cash), "total_includes_frozen": True,
            "unsettled_disjoint": True, "net_unsettled": "0", "active_positions": [
                {"stock_lot_id": lot, "symbol": symbol, "shares": n, "pool_shares": k}
                for lot, symbol, n, k in positions]}


def statement(period, balances, *, events=(), monitors=None, currency="USD", account="lx"):
    return {**bind(currency, account), "status": "verified", "revision": 1, "cash_scope": "allocated",
            "statement_id": "allocation-" + account + currency, "strategy_scope": "overall_option_strategy",
            "start_at_ms": period.effective_start_at_ms, "end_at_ms": period.effective_end_exclusive_at_ms,
            "balance_boundary": period.balance_boundary,
            "complete_for": ["cash", "movements", "monitoring", "stock_positions", "strategy_ledger"],
            "monitors": [{**PROOF, "symbol": symbol, "enabled": enabled, "effective_from_ms": START - 20 * DAY}
                         for symbol, enabled in (monitors or {}).items()],
            "events": list(events), "balances": balances}


def pack(*histories):
    return {"schema_version": "performance_evaluation_evidence.v1",
            "physical_account_bindings": [bind(h["currency"], h["account"]) for h in histories],
            "strategy_pool_history": list(histories)}


def active(identity, day, shares, price, *, symbol="OTHER", currency="USD", target=None, fee=0):
    return TradeEvent(event_id=identity, lot_id=None if target else identity, target_lot_id=target,
        event_type="close" if target else "open", event_time_ms=START + day * DAY,
        contract_key=ContractKey.from_values(broker="futu", account="lx", underlying_symbol=symbol,
            asset_type="stock", option_type=None, strike=None, expiration_ymd=None),
        contracts=Decimal(shares), price=Decimal(price), currency=currency, fees=Decimal(fee),
        source="synthetic", asset_type="stock", raw_payload={"side": "sell" if target else "buy",
        "acquisition_method": "active_buy", "fee_provenance": {"basis": "actual", "amount": str(fee), "source": "synthetic"}})


def receipt(event, internal, cash, **extra):
    return {**PROOF, "kind": "active_fill", "source_id": "payment-" + event.event_id, "source_event_id": event.event_id,
            "at_ms": event.event_time_ms, "cash_at_ms": event.event_time_ms, "side": event.side,
            "stock_lot_id": event.target_lot_id or event.lot_id, "symbol": event.contract_key.underlying_symbol,
            "shares": int(event.contracts), "in_pool_shares": internal, "pool_cash": str(cash), **extra}


def transfer(at, cash):
    return {**PROOF, "kind": "transfer", "transfer_type": "external_cash", "at_ms": at,
            "net_amount": str(cash), "source_id": "flow-" + str(at)}


def price(instrument, at, value, currency="USD", period=WINDOW):
    return {**SCOPE, "currency": currency, "fact_id": f"quote-{instrument.instrument_key}-{at}",
            "instrument_key": instrument.instrument_key, "effective_at_ms": at, "price_basis": "broker_book",
            "price": str(value), "balance_boundary": period.balance_boundary}


def read(writer, facts, period=WINDOW, **kwargs):
    return report(writer, facts, period=period, accounts=kwargs.pop("accounts", ("lx",)), eval_view="capital", **kwargs)


def capital(result, index=0):
    return result["homepage"][index]["capital_efficiency"]


def details(result, kind):
    return [r for r in result["detail"]["rows"] if r["kind"] == kind]


def trading_window(tmp_path, *, currency="USD", kind="statement", sold=False):
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    period = EvaluationWindow(kind, START, END)
    after = kind == "observation"
    opened = option("prior", "open", -1, price=3, currency=currency)
    buy = active("unmonitored", 10, 21, 100, currency=currency)
    for event in (opened, buy, option("close", "close", 20, target="prior", price="1.8", currency=currency)):
        writer.upsert_trade_event(event)
    instrument = OptionInstrumentKey.from_contract_key(opened.contract_key, currency=currency, multiplier=100)
    marks = [price(instrument, START + n * DAY, p, currency, period) for n, p in ((0, 2), (10, 1), (15, 2))]
    held = (("unmonitored", "OTHER", 21, 0),)
    balances = [point(START, 10200), point(buy.event_time_ms, 8100 if after else 10200, *(held if after else ()))]
    events = [receipt(buy, 0, -2100)]
    if sold:
        sale = active("sale", 15, 21, 100, target="unmonitored", currency=currency)
        writer.upsert_trade_event(sale)
        balances.append(point(sale.event_time_ms, 10200 if after else 8100, *(() if after else held)))
        events.append(receipt(sale, 0, 2100))
    balances.append(point(END, 10020 if sold else 7920, *(() if sold else held)))
    facts = pack(statement(period, balances, events=events, monitors={"OTHER": False}, currency=currency))
    facts["supplemental_valuation_marks"] = marks
    return writer, facts, period


@pytest.mark.parametrize("kind", ["statement", "observation"])
@pytest.mark.parametrize("currency", ["USD", "HKD"])
@pytest.mark.parametrize("sold", [False, True])
def test_crossing_position_stays_active_in_every_segment(tmp_path, currency, kind, sold):
    writer, facts, period = trading_window(tmp_path, currency=currency, kind=kind, sold=sold)
    answer = read(writer, facts, period)
    rows = details(answer, "segment")
    assert val(answer["homepage"][0]["earnings"], "net_pnl") == 20
    assert [Decimal(r["strategy_pnl"]) for r in rows] == ([100, -100, 20] if sold else [100, -80])
    assert [Decimal(r["principal"]) for r in rows] == ([10000, 8000, 10000] if sold else [10000, 8000])
    assert val(capital(answer), "allocated_return") == Decimal("-.00063025" if sold else "-.0001")
    assert details(answer, "allocation")[0]["derived_days"]["value"] is None
    assert capital(answer)["full_period_return"]["value"] is None
    assert not answer["perspectives"]["wheel"]


def mixed(tmp_path):
    writer, facts = example(tmp_path, mixed=True)
    points = [point(t, c, ("active", "SYNTH", 10, 10)) for t, c in [(START, 10000), (END, 754)]]
    facts.update(pack(statement(WINDOW, points, monitors={"SYNTH": True})))
    return writer, facts


def test_mixed_ownership_and_freeze_never_multiply_the_same_assets(tmp_path):
    writer, facts = mixed(tmp_path)
    opening, closing = facts["strategy_pool_history"][0]["balances"]
    opening.update(available_cash=8000, frozen_cash=2000, available_cash_excludes_frozen=True)
    closing.pop("cash_total")
    closing.update(available_cash=754, frozen_cash=0, available_cash_excludes_frozen=True)
    answer = read(writer, facts)
    summary, = details(answer, "allocation")
    assert [Decimal(summary[k]) for k in ("opening_equity", "closing_equity", "strategy_pnl",
                                         "excluded_active_pnl", "net_flow")] == [10740, 11094, 154, 200, 0]
    assert val(capital(answer), "allocated_return") == Decimal(154) / 10740
    assert val(answer["accounting"]["equity"]["accounts"][0], "net_pnl") == 354
    assert val(capital(answer), "full_period_average") == 6300
    assert val(capital(answer), "holding_period_average") == 9450
    assert val(capital(answer), "full_period_return") == Decimal(154) / 6300
    assert val(capital(answer), "holding_period_return") == Decimal(154) / 9450
    assert details(answer, "shares")[0]["locked_shares"]["value"] is None
    assert len(details(answer, "segment")) == 1
    assert not details(answer, "movement")


@pytest.mark.parametrize(("change", "reason"), [
    (lambda h: h["balances"][0].update(cash_total=0), "pool_nonpositive_principal"),
    (lambda h: h["balances"][0].update(available_cash=10000, frozen_cash=2000, available_cash_excludes_frozen=True),
     "pool_cash_components_conflict"),
    (lambda h: h["balances"][0].pop("total_includes_frozen"), "pool_cash_basis_unverified"),
    (lambda h: h["balances"][0].update(unsettled_disjoint=False), "pool_unsettled_overlap_unverified"),
    (lambda h: h["events"].clear(), "pool_stock_payment_missing"),
    (lambda h: h["events"][0].update(pool_cash="-2200"), "pool_cash_movement_mismatch"),
    (lambda h: h["events"][0].update(pool_cash="-1200"), "pool_equity_bridge_mismatch"),
    (lambda h: h["events"][0].update(physical_account_ref="different"), "pool_history_scope_mismatch"),
    (lambda h: h["events"][0].update(currency="HKD"), "pool_history_scope_mismatch"),
    (lambda h: h["events"][0].update(at_ms=END), "pool_flow_outside_window"),
    (lambda h: h["monitors"].clear(), "pool_monitor_history_missing"),
    (lambda h: h["monitors"][0].update(effective_from_ms=END), "pool_monitor_history_unverified"),
    (lambda h: h["monitors"][0].update(effective_from_ms=START), "pool_monitor_history_unverified"),
    (lambda h: h.update(revoked=True), "pool_history_withdrawn_or_unverified"),
    (lambda h: h["balances"][-1]["active_positions"][0].update(account="foreign"), "pool_history_scope_mismatch"),
    (lambda h: h["balances"][-1]["active_positions"][0].update(currency="HKD"), "pool_history_scope_mismatch"),
    (lambda h: h["balances"].pop(1), "pool_balance_at_cutoff_missing"),
    (lambda h: h["balances"][-1]["active_positions"][0].update(shares=22), "pool_active_inventory_conflict"),
    (lambda h: h["balances"][1].update(environment="SIMULATE"), "pool_history_scope_mismatch"),
    (lambda h: h.update(environment="SIMULATE"), "pool_physical_account_unverified"),
    (lambda h: h.update(physical_account_ref="someone-else"), "pool_physical_account_unverified"),
    (lambda h: h.update(cash_scope="account"), "pool_allocation_unverified"),
    (lambda h: h["complete_for"].remove("movements"), "pool_movements_coverage_missing"),
])
def test_missing_or_mismatched_funds_leave_canonical_strategy_amount(tmp_path, change, reason):
    writer, facts, period = trading_window(tmp_path)
    change(facts["strategy_pool_history"][0])
    answer = read(writer, facts, period)
    assert val(answer["homepage"][0]["earnings"], "net_pnl") == 20
    result = capital(answer)["allocated_return"]
    assert result["value"] is None and result["missing_reasons"] == [reason]


def test_statement_and_flow_revision_replay_withdrawal_conflict_and_scope(tmp_path):
    writer, facts, _ = trading_window(tmp_path)
    raw = facts["strategy_pool_history"][0]
    raw["events"].append(deepcopy(raw["events"][0]))
    raw["balances"].append(deepcopy(raw["balances"][0]))
    facts["physical_account_bindings"].append(bind())
    facts["strategy_pool_history"].append(deepcopy(raw))
    assert val(capital(read(writer, facts)), "allocated_return") == Decimal("-.0001")
    for delta in ({"revision": 2, "status": "withdrawn"}, {"revision": 2, "withdrawn": True}, {"cash_scope": "other"},
                  {"revision": 2, "end_at_ms": END + 1}, {"revision": 2, "account": "unrelated"},
                  {"revision": 2, "physical_account_ref": "unrelated"}, {"revision": 2, "environment": "SIMULATE"}):
        for order in ((raw, {**raw, **delta}), ({**raw, **delta}, raw)):
            assert capital(read(writer, {**facts, "strategy_pool_history": order}))["allocated_return"]["value"] is None
    raw["events"][1]["pool_cash"] = -5
    assert capital(read(writer, pack(raw)))["allocated_return"]["missing_reasons"] == ["pool_source_conflict"]


def test_same_currency_one_common_grid_with_proven_idle_member(tmp_path):
    writer, facts, _ = trading_window(tmp_path)
    a = facts["strategy_pool_history"][0]
    idle = statement(WINDOW, [point(t, 10000) for t in (START, START+10*DAY, END)], account="spare")
    facts.update(pack(idle, a))
    result = read(writer, facts, accounts=("lx", "spare"))
    summary, = details(result, "allocation")
    assert summary["accounts_n"] == 2 and Decimal(summary["opening_equity"]) == 20000
    assert [Decimal(r["principal"]) for r in details(result, "segment")] == [20000, 18000]
    assert val(capital(result), "allocated_return").quantize(Decimal(".00000001")) == Decimal(".00053333")
    single = read(writer, facts, accounts=("spare",))
    assert val(capital(single), "allocated_return") == 0
    assert not single["homepage"][0]["trade_quality"]["closed_n"]
    facts["strategy_pool_history"] = [a]
    assert capital(read(writer, facts, accounts=("lx", "spare")))["allocated_return"]["value"] is None
    assert val(capital(read(writer, facts)), "allocated_return") == Decimal("-.0001")
    facts["physical_account_bindings"][-1].update(physical_account_ref="synthetic-spare")
    assert capital(read(writer, facts))["allocated_return"]["value"] is None


@pytest.mark.parametrize("kind", ["statement", "observation"])
def test_monitor_partial_exit_reentry_sales_and_fees_are_not_option_profit(tmp_path, kind):
    writer = SQLiteOptionPositionsRepository(tmp_path / "switch.sqlite3")
    period = EvaluationWindow(kind, START, END)
    after = kind == "observation"
    buy = active("add", 2, 15, 120, fee=3)
    sell = active("partial", 3, 10, 130, fee=2, target="old")
    for e in (active("old", -2, 100, 100), buy, sell):
        writer.upsert_trade_event(e)
    def monitor(day, enabled, **extra):
        return {**PROOF, "source_id": f"switch-{day}", "kind": "monitor", "enabled": enabled,
                "at_ms": START + day * DAY, "symbol": "OTHER", **extra}
    events = [monitor(1, True), receipt(buy, 15, -1803), receipt(sell, 10, 1298),
              monitor(4, False, exits=[{"stock_lot_id": "old", "shares": 60}]), monitor(5, True)]
    def stock(at, n, k, add):
        parts = [("old", "OTHER", n, k)]
        if add:
            parts.append(("add", "OTHER", 15, 15))
        return point(at, 19495 if add else 20000, *parts)
    points = [stock(START, 100, 0, False), stock(START+DAY, 100, 100 if after else 0, False),
              stock(START+4*DAY, 90, 30 if after else 90, True), stock(START+5*DAY, 90, 90 if after else 30, True),
              stock(END, 90, 90, True)]
    facts = pack(statement(period, points, events=events[::-1], monitors={"OTHER": False}))
    facts["supplemental_valuation_marks"] = [price(StockInstrumentKey("OTHER", "USD"), START + day*DAY, p, period=period)
        for day, p in ((1, 110), (4, 115), (5, 120), (30, 119))]
    result = read(writer, facts, period)
    assert val(capital(result), "allocated_return") == 0
    summary, = details(result, "allocation")
    assert Decimal(summary["excluded_active_pnl"]) == 119 * 105 - 505 - 11300
    assert [Decimal(m["net_flow"]) for m in details(result, "movement")] == [11000, 0, 0, -6900, 7200]
    assert [Decimal(r["principal"]) for r in details(result, "segment")] == [20000, 31000, 19495 + 115*45, 19495+120*105]
    assert Decimal(summary["strategy_pnl"]) == 0 and Decimal(summary["net_flow"]) == 11300
    facts["supplemental_valuation_marks"].pop(1)
    assert capital(read(writer, facts, period))["allocated_return"]["missing_reasons"] == ["pool_active_price_missing"]


def test_requested_clock_and_explicit_boundary_are_not_interchangeable(tmp_path):
    from test_evaluation_cutoff import current
    writer, facts, _ = trading_window(tmp_path)
    now = current(writer, facts)
    assert now["period"]["snapshot_status"] == "unavailable"
    assert capital(now)["allocated_return"]["missing_reasons"] == ["pool_future_balance_unusable"]
    assert val(now["homepage"][0]["earnings"], "net_pnl") == 20
    assert val(capital(read(writer, facts)), "allocated_return") == Decimal("-.0001")
    all_selected = read(writer, facts, accounts=("lx", "unbound"))
    assert capital(all_selected)["allocated_return"]["missing_reasons"] == ["pool_account_coverage_missing"]


@pytest.mark.parametrize("shares", [0, 100, 109, 110, 111])
def test_assigned_and_active_quantity_must_explain_the_complete_book(tmp_path, shares):
    from test_evaluation_behavior import position, snapshot
    writer, facts = mixed(tmp_path)
    facts["custody_observations"] = [snapshot(**bind(), positions=[position(shares=shares)] if shares else [])]
    out = read(writer, facts)
    if shares == 110:
        assert val(capital(out), "allocated_return") == Decimal(154) / 10740
    else:
        assert capital(out)["allocated_return"]["missing_reasons"] == ["pool_custody_inventory_conflict"]
    assert val(out["homepage"][0]["earnings"], "net_pnl") == 154
    assert val(capital(out), "full_period_average") == 6300


@pytest.mark.parametrize("kind", ["statement", "observation"])
def test_transfer_and_option_profit_at_one_millisecond_require_proof_of_order(tmp_path, kind):
    writer = SQLiteOptionPositionsRepository(tmp_path / "order.sqlite3")
    period = EvaluationWindow(kind, START, END)
    prior = option("first", "open", -1, price=2)
    end = option("exit", "close", 5, price=1, target="first")
    for event in (prior, end):
        writer.upsert_trade_event(event)
    cut = end.event_time_ms
    before = kind == "statement"
    points = [point(START, 1200), point(cut, 1200 if before else 2100), point(END, 2100)]
    facts = pack(statement(period, points, events=[transfer(cut, 1000)]))
    key = OptionInstrumentKey.from_contract_key(prior.contract_key, currency="USD", multiplier=100)
    facts["supplemental_valuation_marks"] = [price(key, t, 2, period=period) for t in (START, cut)]
    for order in (None, "before_other_events", "after_other_events"):
        if order:
            points[1]["flow_order"] = order
        result = read(writer, facts, period)
        assert val(result["homepage"][0]["earnings"], "net_pnl") == 100
        if order == ("before_other_events" if before else "after_other_events"):
            assert val(capital(result), "allocated_return") == Decimal(100) / (2000 if before else 1000)
        else:
            assert capital(result)["allocated_return"]["missing_reasons"] == ["pool_simultaneous_flow_order_unverified"]


@pytest.mark.parametrize("after", [True, False])
def test_net_external_cash_follows_actual_settlement_partial_funding_and_returns(tmp_path, after):
    writer = SQLiteOptionPositionsRepository(tmp_path / "cash.sqlite3")
    period = EvaluationWindow("observation" if after else "statement", START, END)
    buy = active("add", 5, 12, 100, fee=4)
    sell = active("reduce", 15, 7, 130, fee=3, target="add")
    for event in (buy, sell):
        writer.upsert_trade_event(event)
    debited, received = START+7*DAY, START+18*DAY
    events = [receipt(buy, 0, -1000, cash_at_ms=debited), receipt(sell, 0, 680, cash_at_ms=received)]
    points = [point(START, 5000), point(debited, 4000 if after else 5000, ("add", "OTHER", 12, 0)),
              point(received, 4680 if after else 4000, ("add", "OTHER", 5, 0)), point(END, 4680, ("add", "OTHER", 5, 0))]
    facts = pack(statement(period, points, events=events, monitors={"OTHER": False}))
    result = read(writer, facts, period)
    assert [(r["at_ms"], Decimal(r["net_flow"])) for r in details(result, "movement")] == [(debited, -1000), (received, 680)]
    assert [Decimal(r["principal"]) for r in details(result, "segment")] == [5000, 4000, 4680]
    assert val(capital(result), "allocated_return") == 0
    assert Decimal(details(result, "allocation")[0]["net_flow"]) == -320
    events[1]["pool_cash"] = 908
    assert capital(read(writer, facts, period))["allocated_return"]["missing_reasons"] == ["pool_cash_movement_mismatch"]


def test_same_source_and_batch_control_internal_transfers_and_exact_endpoints(tmp_path):
    writer = SQLiteOptionPositionsRepository(tmp_path / "flows.sqlite3")
    at = START + 5*DAY
    x, y = transfer(at, 1000), {**transfer(at, -1000), "source_id": "different"}
    raw = statement(WINDOW, [point(START, 10000), point(END, 10000)], events=[x, y])
    assert capital(read(writer, pack(raw)))["allocated_return"]["missing_reasons"] == ["pool_simultaneous_flow_unverified"]
    x["batch_id"] = y["batch_id"] = "same"
    raw["events"].append(deepcopy(x))
    result = read(writer, pack(raw))
    assert len(details(result, "movement")) == 2
    assert len(details(result, "segment")) == 1 and val(capital(result), "allocated_return") == 0
    for kind, at, principal in (("statement", START, 11000), ("observation", END, 10000)):
        period = EvaluationWindow(kind, START, END)
        raw = statement(period, [point(START, 10000), point(END, 11000)], events=[transfer(at, 1000)])
        part, = details(read(writer, pack(raw), period), "segment")
        assert Decimal(part["principal"]) == principal and Decimal(part["strategy_pnl"]) == 0


@pytest.mark.parametrize("position", ["active", "assigned", "option"])
@pytest.mark.parametrize("other", [
    {"environment": "SIMULATE"}, {"physical_account_ref": "other"}, {"currency": "HKD"},
    {"raw": {"physical_account_ref": "other"}},
])
def test_allocated_capital_checks_only_the_effective_bound_valuation(tmp_path, position, other):
    if position == "option":
        writer, facts, _ = trading_window(tmp_path)
    else:
        writer, facts = mixed(tmp_path)
    initial = read(writer, facts)
    expected = val(capital(initial), "allocated_return")
    marks = facts["supplemental_valuation_marks"]
    mark = marks[0 if position == "active" else 1]
    fixed = {**mark, "fact_id": "correction", "supersedes_fact_id": mark["fact_id"], **bind()}
    mark.update(other)
    result = read(writer, facts)
    assert capital(result)["allocated_return"]["missing_reasons"] == ["pool_history_scope_mismatch"]
    assert result["homepage"][0]["earnings"] == initial["homepage"][0]["earnings"]
    marks.append(fixed)
    marks.append({**mark, "fact_id": "later", "effective_at_ms": END + 1})
    for _ in range(2):
        marks.reverse()
        assert val(capital(read(writer, facts)), "allocated_return") == expected


@pytest.mark.parametrize("opened", [-1, 1])
def test_active_origin_uses_canonical_lot_with_or_without_explicit_id(tmp_path, opened):
    lot = ("lot_alpha", "OTHER", 10, 10)
    for explicit in (False, True):
        writer = SQLiteOptionPositionsRepository(tmp_path / f"{explicit}.sqlite3")
        buy = replace(active("alpha", opened, 10, 100), lot_id=lot[0] if explicit else None)
        for e in (buy, option("p", "open", 5, price=2), option("c", "close", 6, price=1, target="p")):
            writer.upsert_trade_event(e)
        start = point(START, 9000, lot) if opened < 0 else point(START, 10000)
        events = [] if opened < 0 else [receipt(buy, 10, -1000, stock_lot_id=lot[0])]
        facts = pack(statement(WINDOW, [start, point(END, 9100, lot)], events=events, monitors={"OTHER": True}))
        facts["supplemental_valuation_marks"] = [price(StockInstrumentKey("OTHER", "USD"), t, 100) for t in (START, END)]
        out = read(writer, facts)
        assert val(capital(out), "allocated_return") == Decimal("0.01")
        assert details(out, "shares")[0]["allocated_active_shares"] == "10"


@pytest.mark.parametrize(("at", "shares", "value"), [(START, 10, 74), (END, 110, 94)])
def test_two_conflicting_live_books_do_not_turn_into_an_absent_book(tmp_path, at, shares, value):
    from test_evaluation_behavior import position, snapshot
    writer, facts = mixed(tmp_path)
    def obs(name, quote, revision=1):
        return snapshot(**bind(), observed_at_ms=at, snapshot_id=name, revision=revision,
                        positions=[position(shares, quote)])
    books = facts["custody_observations"] = [obs("first", value+1), obs("second", value+2)]
    for _ in range(2):
        result = read(writer, facts)
        if at == END:
            assert capital(result)["allocated_return"]["value"] is None
            assert result["homepage"][0]["earnings"]["net_pnl"]["value"] is None
            assert "valuation_fact_conflict" in result["homepage"][0]["earnings"]["net_pnl"]["missing_reasons"]
            assert val(result["homepage"][0]["earnings"], "verified_subtotal") == 254
        else:
            assert capital(result)["allocated_return"]["missing_reasons"] == ["pool_stock_price_conflict"]
            assert val(result["homepage"][0]["earnings"], "net_pnl") == 154
        books.reverse()
    books.extend([obs("first", value, 2), obs("second", value, 2)])
    assert val(capital(read(writer, facts)), "allocated_return") == Decimal(154) / 10740
    for book in books:
        book["positions"][0].pop("nominal_price")
    assert val(capital(read(writer, facts)), "allocated_return") == Decimal(154) / 10740


@pytest.mark.parametrize("kind", ["statement", "observation"])
@pytest.mark.parametrize("sell", [True, False])
@pytest.mark.parametrize("at_cut", [True, False])
def test_non_monitored_fill_and_its_cash_cross_the_year_only_once(tmp_path, kind, sell, at_cut):
    writer = SQLiteOptionPositionsRepository(tmp_path / "cross-year.sqlite3")
    lot = ("old", "OTHER", 21, 0)
    if sell:
        writer.upsert_trade_event(active("old", -8, 21, 100))
    fill = active("sold", -1, 21, 100, target="old") if sell else active("old", -1, 21, 100)
    for e in (fill, option("a", "open", -4, price=2), option("b", "close", -3, price=1, target="a"),
              option("p", "open", 3, price=2), option("x", "close", 4, price=1, target="p")):
        writer.upsert_trade_event(e)
    net = 2100 if sell else -2100
    at = START if at_cut else START + DAY
    old, new = ((lot,), ()) if sell else ((), (lot,))
    event = receipt(fill, 0, net, cash_at_ms=at)
    left, right = START - 5*DAY, END
    cash_cut = 10000 + (net if kind == "observation" else 0)
    first, mark, last = point(left, 9900, *old), point(at, cash_cut, *new), point(right, 10100 + net, *new)
    middle = mark if at_cut else point(START, 10000, *new)
    def run(start, end, values, rows):
        period = EvaluationWindow(kind, start, end)
        return read(writer, pack(statement(period, values, events=rows, monitors={"OTHER": False})), period)
    full = run(left, right, [first, mark, last], [event])
    before = run(left, START, [first, middle], [event])
    in_left = at_cut and kind == "observation"
    after = run(START, right, [middle, last] if at_cut else [middle, mark, last], [] if in_left else [event])
    assert [Decimal(details(r, "allocation")[0]["net_flow"]) for r in (before, after, full)] == [
        net if in_left else 0, 0 if in_left else net, net]
    a, b, total = [val(capital(r), "allocated_return") for r in (before, after, full)]
    assert a == Decimal(100) / 9900 and b == Decimal(100) / (10000 + net)
    assert total == a + (1 + a)*b
    flows = details(before, "movement") + details(after, "movement")
    assert flows == details(full, "movement") and len(flows) == 1 and flows[0]["at_ms"] == at


@pytest.mark.parametrize("kind", ["statement", "observation"])
@pytest.mark.parametrize("sell", [False, True])
def test_internal_purchase_or_sale_needs_unsettled_proof_across_cutoff(tmp_path, kind, sell):
    writer = SQLiteOptionPositionsRepository(tmp_path / "settle.sqlite3")
    if sell:
        writer.upsert_trade_event(active("old", -8, 21, 100))
    fill = active("sold", -1, 21, 100, target="old") if sell else active("old", -1, 21, 100)
    writer.upsert_trade_event(fill)
    net = 2100 if sell else -2100
    lot = ("old", "OTHER", 21, 21)
    old, new = ((lot,), ()) if sell else ((), (lot,))
    event = receipt(fill, 21, net, cash_at_ms=START+DAY)
    middle = dict(point(START, 10000, *new), net_unsettled=net)
    for first, last in ((point(START-5*DAY, 10000, *old), middle), (middle, point(END, 10000+net, *new))):
        period = EvaluationWindow(kind, first["at_ms"], last["at_ms"])
        data = pack(statement(period, [first, last], events=[event], monitors={"OTHER": True}))
        data["supplemental_valuation_marks"] = [price(StockInstrumentKey("OTHER", "USD"), p["at_ms"], 100, period=period)
                                                   for p in (first, last)]
        answer = read(writer, data, period)
        assert val(capital(answer), "allocated_return") == 0
        assert Decimal(details(answer, "allocation")[0]["excluded_active_pnl"]) == 0
        assert len(details(answer, "movement")) == int(first is middle)
        middle["net_unsettled"] = 0
        assert capital(read(writer, data, period))["allocated_return"]["missing_reasons"] == ["pool_equity_bridge_mismatch"]
        middle["net_unsettled"] = net


@pytest.mark.parametrize("kind", ["statement", "observation"])
@pytest.mark.parametrize("currency", ["HKD", "USD"])
@pytest.mark.parametrize("sell", [True, False])
def test_prior_monitored_fill_cannot_become_an_external_flow_on_payment(tmp_path, kind, currency, sell):
    writer = SQLiteOptionPositionsRepository(tmp_path / "paid.sqlite3")
    period = EvaluationWindow(kind, START, END)
    if sell:
        writer.upsert_trade_event(active("old", -8, 42, 100, currency=currency))
    fill = active("sale" if sell else "old", -1, 21, 100, currency=currency, target="old" if sell else None)
    for event in (fill, option("o", "open", 1, price=2, currency=currency),
                  option("x", "close", 2, price=1, target="o", currency=currency)):
        writer.upsert_trade_event(event)
    pay, amount = START + 3*DAY, 2100 if sell else -2100
    cash = 10000 - 2100 - amount
    held = ("old", "OTHER", 21, 21)
    first = dict(point(START, cash, held), net_unsettled=amount)
    last = point(END, 8000, held)
    middle = dict(last, at_ms=pay) if kind == "observation" else dict(point(pay, cash+100, held), net_unsettled=amount)
    proof = receipt(fill, 21, amount, cash_at_ms=pay)
    raw = statement(period, [first, middle, last], events=[proof], monitors={"OTHER": True}, currency=currency)
    facts = pack(raw)
    facts["supplemental_valuation_marks"] = [
        price(StockInstrumentKey("OTHER", currency), t, 100, currency, period) for t in (START, pay, END)]
    result = read(writer, facts, period)
    assert val(capital(result), "allocated_return") == Decimal(".01")
    payment, = details(result, "movement")
    assert Decimal(payment["net_flow"]) == 0 and Decimal(payment["internal_cash"]) == amount
    proof["in_pool_shares"] = first["net_unsettled"] = middle["net_unsettled"] = 0
    conflict = read(writer, facts, period)
    assert val(conflict["homepage"][0]["earnings"], "net_pnl") == 100
    assert capital(conflict)["allocated_return"]["missing_reasons"] == ["pool_stock_allocation_unverified"]
    for lag in (0, 1):
        raw["monitors"][0]["effective_from_ms"] = fill.event_time_ms + lag
        result = read(writer, facts, period)
        assert capital(result)["allocated_return"]["missing_reasons"] == ["pool_monitor_history_unverified"]


@pytest.mark.parametrize("currency", ["HKD", "USD"])
@pytest.mark.parametrize("kind", ["statement", "observation"])
@pytest.mark.parametrize("sold", [True, False])
@pytest.mark.parametrize("delayed_buy", [True, False])
def test_closed_monitor_prior_outside_lot_cannot_supply_inside_shares(tmp_path, currency, kind, sold, delayed_buy):
    writer = SQLiteOptionPositionsRepository(tmp_path / "prior.sqlite3")
    period = EvaluationWindow(kind, START, END)
    buy = active("outside", -2, 21, 100, currency=currency)
    sale = active("sold", -1, 21, 100, target="outside", currency=currency)
    for event in (buy, option("o", "open", 1, price=2, currency=currency),
                  option("x", "close", 2, price=1, target="o", currency=currency)):
        writer.upsert_trade_event(event)
    if sold:
        writer.upsert_trade_event(sale)
    debit, credit = START+3*DAY, START+4*DAY
    for pooled in (0, 21):
        events = [receipt(buy, 0, -2100, cash_at_ms=debit)] if delayed_buy else []
        if sold:
            events.append(receipt(sale, pooled, 2100, cash_at_ms=credit))
        points = []
        for at in [START, *(e["cash_at_ms"] for e in events), END]:
            got = sold and (at > credit or (kind == "observation" and at == credit))
            paid = delayed_buy and (at > debit or (kind == "observation" and at == debit))
            cash = 10000 + 100*(at > START) + 2100*(got-paid)
            stock = [] if sold else [("outside", "OTHER", 21, pooled)]
            points.append(dict(point(at, cash, *stock), net_unsettled=100*pooled if sold and not got else 0))
        raw = statement(period, points, events=events, monitors={"OTHER": False}, currency=currency)
        facts = pack(raw)
        facts["supplemental_valuation_marks"] = [price(StockInstrumentKey("OTHER", currency), r["at_ms"],
                                                     100, currency, period) for r in points]
        for _ in range(2):
            result = read(writer, facts, period)
            assert val(result["homepage"][0]["earnings"], "net_pnl") == 100
            if pooled:
                gap = "pool_stock_allocation_unverified" if sold else "pool_active_inventory_conflict"
                assert capital(result)["allocated_return"]["missing_reasons"] == [gap]
                assert not details(result, "segment") and not details(result, "day")
            else:
                assert val(capital(result), "allocated_return") == Decimal(".01")
                assert Decimal(details(result, "segment")[0]["principal"]) == 10000
            raw["events"].reverse()
        if not delayed_buy and pooled:
            # Only the monitor history changes. These shares now predate
            # shutdown and the same evidence supports their retention.
            raw["monitors"][0]["effective_from_ms"] = buy.event_time_ms + 1
            retained = read(writer, facts, period)
            assert val(capital(retained), "allocated_return") == Decimal(100) / 12100
            assert Decimal(details(retained, "allocation")[0]["net_flow"]) == 0


@pytest.mark.parametrize("bad_kind", ["malformed", "revision_conflict"])
def test_monitor_switch_rejects_invalid_or_disputed_custody_even_with_supplemental(tmp_path, bad_kind):
    from test_evaluation_behavior import position, snapshot

    writer, facts = mixed(tmp_path)
    history, = facts["strategy_pool_history"]
    at = START + DAY * 23
    history["events"] = [{**PROOF, "kind": "monitor", "source_id": "disable", "symbol": "SYNTH",
                          "enabled": False, "at_ms": at, "exits": [{"stock_lot_id": "active", "shares": 4}]}]
    history["balances"].insert(1, point(at, 10000 + 197 + 89 - 9500, ("active", "SYNTH", 10, 10)))
    history["balances"][-1]["active_positions"][0]["pool_shares"] = 6
    issued = option("cc", "open", 21, option_type="call", strike=100, price=".90")
    contract = OptionInstrumentKey.from_contract_key(issued.contract_key, currency="USD", multiplier=100)
    facts["supplemental_valuation_marks"] += [
        price(StockInstrumentKey("SYNTH", "USD"), at, 92),
        price(contract, at, ".75"),
    ]
    assert val(capital(read(writer, facts)), "allocated_return") is not None
    if bad_kind == "malformed":
        facts["custody_observations"] = [
            snapshot(**bind(), observed_at_ms=at, snapshot_id="sw-bad", positions=[position(110, 92), {}]),
        ]
    else:
        facts["custody_observations"] = [
            snapshot(**bind(), observed_at_ms=at, snapshot_id="sw-rev", positions=[position(110, 92)]),
            snapshot(**bind(), observed_at_ms=at, snapshot_id="sw-rev", positions=[position(110, 93)]),
        ]
    blocked = read(writer, facts)
    assert capital(blocked)["allocated_return"]["missing_reasons"] == ["pool_stock_price_conflict"]
