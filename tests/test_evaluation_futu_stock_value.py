"""Entirely synthetic stock books. Use signed run archives and the ordinary evaluation entry."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json

import pytest

from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import StockInstrumentKey
from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tools import positions
from src.application.futu_position_book import evidence_digest
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.performance import query_http
from src.infrastructure.option_performance_client import query_option_performance
from test_evaluation_archive import EXTERNAL, TICK, archive, contract, evaluate, runtime
from test_evaluation_behavior import two_batches, void
from test_evaluation_cutoff import NOW, control_screen
from test_evaluation_dispatch import call_bot
from test_evaluation_dynamic_pool import PROOF, active, details, point, price, statement
from test_evaluation_inventory_proof import direct_sale, settlement
from test_evaluation_phase1 import DAY, SCOPE, START, example, option, report, val
from test_evaluation_pool_dispatch import _cli, _pages
from test_evaluation_retention import _collect, _fresh_query, _rotate
from test_performance_query_service import TOKEN, _running


def stock(currency="USD", *, shares=300, price="91.123", total="27336.80"):
    code = "HK.00700" if currency == "HKD" else "US.SYNTH"
    return {"code": code, "currency": currency, "acc_id": EXTERNAL, "qty": shares,
            "nominal_price": price, "market_val": total, "sec_type": "STOCK"}


def assigned(root, currency="USD", count=2, writer=None):
    writer = writer or SQLiteOptionPositionsRepository(root / "output_shared/state/option_positions.sqlite3")
    spec = {"symbol": "00700" if currency == "HKD" else "SYNTH", "currency": currency}
    writer.upsert_trade_event(option("put-" + currency, "open", 1, contracts=count, price="2", **spec))
    for n in range(count):
        writer.upsert_trade_event(option(f"delivered-{currency}-{n}", "assignment", 5 + n,
                                  target="put-" + currency, settlement={**settlement("buy"), "currency": currency},
                                  **spec))
    return writer


def lots(result):
    return result["accounting"]["contributions"]["assigned_stock"]["lots"]


@pytest.mark.parametrize("currency", ["HKD", "USD"])
@pytest.mark.parametrize("total", ["27336.80", "27337.00"])
def test_two_deliveries_share_only_their_fraction_of_the_native_book(tmp_path, monkeypatch, currency, total):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, currency)
    archive(tmp_path, raw_rows=[stock(currency, total=total)])
    result = evaluate(writer)
    assert result["period"]["valuation_end_at_ms"] == TICK
    home, = result["homepage"]
    held = (Decimal(total) * 2 / 3).quantize(Decimal("0.000001"))
    assert val(home["behavior"], "known_subtotal") == held - 19000 + 400
    assert val(home["earnings"], "verified_subtotal") == held - 19000 + 400
    assert sum(val(r, "closing_signed_value") for r in lots(result)) == held
    assert home["behavior"]["gap_counts"] == {"stock_dividend_completeness_unproven": 2}
    assert home["behavior"]["net_pnl"]["value"] is None
    proof = [r["stock_book_allocation"]["closing"] for r in lots(result)]
    assert [p["preceding_shares"] for p in proof] == ["0", "100"]
    for mark in proof:
        assert Decimal(mark["nominal_less_market_value"]) == Decimal("27336.90") - Decimal(total)
        assert mark["market_value"] == total


def test_cumulative_value_when_all_three_deliveries_have_nonterminating_shares(tmp_path, monkeypatch):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, count=3)
    archive(tmp_path, raw_rows=[stock()])
    result = evaluate(writer)
    assert [val(lot, "closing_signed_value") for lot in lots(result)] == [
        Decimal("9112.266667"), Decimal("9112.266666"), Decimal("9112.266667")]
    assert val(result["homepage"][0]["behavior"], "known_subtotal") == Decimal("-563.20")


@pytest.mark.parametrize("currency", ["HKD", "USD"])
@pytest.mark.parametrize(("price", "total", "accepted"), [
    # 110 x .001 / 2 plus .01 / 2. At exactly .06 the intervals just touch.
    ("90", "9900.05", True), ("90.0", "9899.95", True), ("90.000", "9900.06", False),
    ("90", "9899.94", False), ("90", "9900.07", False), ("90.0", "9899.93", False),
    ("90", "9910", False), ("90.0001", "9900.03", False), ("90", "9900.001", False),
    ("90.0001", "9900.011", True), (None, "9900.01", False), ("0", "0.01", False),
    ("0.001", "0", False), ("90", None, False),
])
def test_quote_grid_is_source_specific_and_does_not_expand_on_trailing_zeros(
        tmp_path, monkeypatch, currency, price, total, accepted):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, currency, count=1)
    archive(tmp_path, raw_rows=[stock(currency, shares=110, price=price, total=total)])
    data = evaluate(writer)
    got = lots(data)[0]["closing_signed_value"]["value"]
    if accepted:
        assert Decimal(got) == (Decimal(total) * 100 / 110).quantize(Decimal(".000001"))
    else:
        assert got is None
    assert data["period"]["valuation_end_at_ms"] == TICK


@pytest.mark.parametrize("problem", ["time", "source-time", "origin-time", "unknown", "foreign", "simulated",
                                      "currency", "short", "shortage", "conflict", "revised", "withdrawn"])
def test_only_reconciled_current_native_position_can_supply_the_amount(tmp_path, monkeypatch, problem):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path)
    stale = datetime.fromtimestamp((TICK - 1) / 1000, timezone.utc).isoformat()

    def mutate(context, book):
        src = book["rows"][0]["source_row"]
        if problem == "time":
            book["source_as_of_utc"] = stale
        elif problem == "source-time":
            src["source_as_of_utc"] = stale
        elif problem == "origin-time":
            book["source_evidence"][0]["original_time"] = stale
        elif problem == "unknown":
            book["source_evidence"][0]["source"] = "unverified"
        elif problem == "foreign":
            src["acc_id"] = str(int(EXTERNAL) + 1)
        elif problem == "simulated":
            src["trd_env"] = "SIMULATE"
        elif problem == "currency":
            src["currency"] = "HKD"
        elif problem == "short":
            src["positionSide"] = "SHORT"

    row = stock(shares=199, price=90, total="17910.01") if problem == "shortage" else stock()
    archive(tmp_path, raw_rows=[row], mutate=mutate)
    if problem in ("conflict", "revised", "withdrawn"):
        higher = problem != "conflict"
        archive(tmp_path, "second", raw_rows=[stock(total="27337.10" if higher else "27336.81")],
                mutate=lambda _, book: book.update(revision=2 if higher else 1, withdrawn=problem == "withdrawn"))
    result = evaluate(writer)
    assert len(lots(result)) == 2 and all(r["closing_signed_value"]["value"] is None for r in lots(result))
    assert val(result["homepage"][0]["behavior"], "known_subtotal") == 400


@pytest.mark.parametrize("primary,delta", [(False, -1), (False, 0), (False, 1), (True, 1)])
def test_receipt_uses_observation_then_as_of_without_shifting_the_book(tmp_path, monkeypatch, primary, delta):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path)

    def stamp(offset):
        return datetime.fromtimestamp((TICK + offset) / 1000, timezone.utc).isoformat()

    def set_time(context, book):
        if not primary:
            context.pop("source_observed_at")
        context["as_of_utc"] = stamp(delta)

    archive(tmp_path, raw_rows=[stock()], mutate=set_time, metadata={
        "source_as_of_utc": stamp(0 if primary else delta), "prepared_at_utc": stamp(10),
        "promoted_at_utc": stamp(10)})
    result = evaluate(writer)
    assert result["period"]["valuation_end_at_ms"] == TICK
    assert val(result["homepage"][0]["behavior"], "known_subtotal") == (
        Decimal("-375.466667") if primary or not delta else 400)
    assert all((r["closing_signed_value"]["value"] is not None) == (primary or not delta) for r in lots(result))


@pytest.mark.parametrize("currency", ["USD", "HKD"])
@pytest.mark.parametrize("sold,quantity,expected", [
    (0, 100, False), (0, 109, False), (0, 110, True), (0, 140, True), (1, 109, True), (10, 100, True),
])
def test_rounded_book_reserves_native_active_inventory_without_cash_statements(
        tmp_path, monkeypatch, currency, sold, quantity, expected):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, currency, count=1)
    symbol = "SYNTH" if currency == "USD" else "00700"
    writer.upsert_trade_event(active("held", -2, 10, 74, symbol=symbol, currency=currency))
    if sold:
        writer.upsert_trade_event(active("reduce", 15, sold, 94, symbol=symbol, currency=currency, target="held"))
    total = f"{quantity * 94}.02"
    archive(tmp_path, raw_rows=[stock(currency, shares=quantity, price=94, total=total)])
    result = evaluate(writer)
    got = lots(result)[0]["closing_signed_value"]["value"]
    if expected:
        assert Decimal(got) == (Decimal(total) * 100 / quantity).quantize(Decimal(".000001"))
    else:
        assert got is None and val(result["homepage"][0]["behavior"], "known_subtotal") == 200


@pytest.mark.parametrize("case", ["boundary", "late", "void", "foreign", "other", "exact", "independent"])
def test_active_sales_require_valid_scope_and_time_without_weakening_other_prices(tmp_path, monkeypatch, case):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, count=1)
    writer.upsert_trade_event(active("held", -2, 10, 74, symbol="OTHER" if case == "other" else "SYNTH"))
    if case in ("boundary", "late", "void", "foreign"):
        sale = active("sale", 12, 10, 94, symbol="SYNTH", target="held")
        if case == "foreign":
            sale = replace(sale, raw_payload={**sale.raw_payload, "acc_id": str(int(EXTERNAL) + 1)})
        if case in ("boundary", "late"):
            sale = replace(sale, event_time_ms=TICK + int(case == "late"))
        writer.upsert_trade_event(sale)
        if case == "void":
            writer.upsert_trade_event(replace(void(sale), event_time_ms=TICK - 1))
    archive(tmp_path, raw_rows=[stock(shares=100, price=94, total=9400 if case == "exact" else "9400.02")])
    facts = {"schema_version": "performance_evaluation_evidence.v1"}
    if case == "independent":
        period = EvaluationWindow("observation", START - 1, TICK)
        facts["supplemental_valuation_marks"] = [price(StockInstrumentKey("SYNTH", "USD"), TICK, 93, period=period)]
    row, = lots(evaluate(writer, facts=facts))
    expected = {"exact": 9400, "independent": 9300, "other": Decimal("9400.02"), "boundary": Decimal("9400.02")}
    if case in expected:
        assert val(row, "closing_signed_value") == expected[case]
    else:
        assert row["closing_signed_value"]["value"] is None


@pytest.mark.parametrize("mirrored", [False, True])
@pytest.mark.parametrize("quantity", [199, 200])
@pytest.mark.parametrize("prior", [False, True])
def test_active_cc_delivery_frees_a_single_quantity_at_release(tmp_path, monkeypatch, mirrored, quantity, prior):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, count=1)
    writer.upsert_trade_event(active("held", -2, 200, 80, symbol="SYNTH"))
    release = 3 if prior else 14
    writer.upsert_trade_event(option("cc", "open", -1, option_type="call", strike="100", price="1"))
    writer.upsert_trade_event(option("called", "assignment", 2, option_type="call", strike="100", target="cc",
        settlement={**settlement("sell", target="held"), "event_time_ms": START + release * DAY}))
    if mirrored:
        writer.upsert_trade_event(active("delivered", release, 100, 100, symbol="SYNTH", target="held"))
    for day in (13, 14):
        at = START + day * DAY
        archive(tmp_path, f"at-{day}", at=at, raw_rows=[
            stock(shares=quantity, price=94, total=f"{quantity * 94}.02")])
    row, = lots(evaluate(writer, period=EvaluationWindow("observation", START + 13 * DAY, START + 14 * DAY)))
    endpoints = set(row.get("stock_book_allocation", {}))
    assert endpoints == (set() if quantity < 200 else {"opening", "closing"} if prior else {"closing"})
    if prior and quantity == 200:
        assert val(row, "closing_signed_value") == Decimal("9400.01")
    else:
        assert row["closing_signed_value"]["value"] is None
    # A quantity match alone must not clear a separate disposal-allocation gap.
    if not prior:
        assert "stock_sale_allocation_unverified" in row["closing_signed_value"]["missing_reasons"]


@pytest.mark.parametrize("currency", ["HKD", "USD"])
@pytest.mark.parametrize("case,quantity,accepted", [
    ("valid", 200, True), ("future", 200, False), ("future", 300, True),
    ("sold100", 100, True), ("sold101", 100, False), ("sold101", 199, True),
    ("foreign", 200, False), ("nested", 200, False), ("simulate", 200, False),
    ("second", 100, True), ("overdraw", 100, False), ("overdraw", 199, True),
])
def test_delivery_cannot_consume_a_future_short_or_foreign_batch(
        tmp_path, monkeypatch, currency, case, quantity, accepted):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, currency, count=1)
    terms = {"symbol": "SYNTH" if currency == "USD" else "00700", "currency": currency}
    release = START - 5 * DAY
    buy = active("held", -10, 200, 80, **terms)
    if case == "future":
        buy = replace(buy, event_time_ms=release + 1)
    writer.upsert_trade_event(replace(buy, raw_payload={**buy.raw_payload, "acc_id": EXTERNAL}))
    if case.startswith("sold") or case == "overdraw":
        sold = 1 if case == "overdraw" else int(case[4:])
        writer.upsert_trade_event(active("sale", -7, sold, 98, target="held", **terms))
    n = 2 if case in ("second", "overdraw") else 1
    call = option("call", "open", -8, contracts=n, option_type="call", strike=100, price=1, **terms)
    other = str(int(EXTERNAL) + 1)
    owner = {"foreign": {"acc_id": other}, "simulate": {"trd_env": "SIMULATE"},
             "nested": {"broker_account_ref": {"external_account_id": other}}}.get(case, {"acc_id": EXTERNAL})
    writer.upsert_trade_event(replace(call, raw_payload={**call.raw_payload, **owner}))
    for k in range(n):
        receipt = {**settlement("sell", target="held"), "currency": currency, "event_time_ms": release + k * DAY}
        writer.upsert_trade_event(option(f"called-{k}", "assignment", -6 + k, option_type="call", strike=100,
                                         settlement=receipt, target="call", **terms))
    total = Decimal(quantity * 94) + Decimal(".02")
    archive(tmp_path, raw_rows=[stock(currency, shares=quantity, price=94, total=str(total))])
    facts = {"schema_version": "performance_evaluation_evidence.v1", "corporate_actions_and_income": [
        {**SCOPE, "currency": currency, "kind": "coverage", "all_stock_lots": True, "covered_kinds": ["dividend"],
         "status": "completeness_proven", "start_at_ms": START - 1, "end_exclusive_at_ms": TICK + 1}]}
    data = evaluate(writer, facts=facts)
    home, = data["homepage"]
    lot, = lots(data)
    if accepted:
        marked = (total * 100 / quantity).quantize(Decimal(".000001"))
        assert val(lot, "closing_signed_value") == marked
        assert val(home["behavior"], "net_pnl") == val(home["earnings"], "net_pnl") == marked - 9300
    else:
        assert lot["closing_signed_value"]["value"] is None
        assert val(home["behavior"], "known_subtotal") == 200
        assert home["behavior"]["net_pnl"]["value"] is home["earnings"]["net_pnl"]["value"] is None


def test_untrusted_file_and_option_rows_stay_exact(tmp_path, monkeypatch):
    writer, facts = two_batches(tmp_path)
    obs, = facts["custody_observations"]
    obs["_native_futu"] = True
    obs["positions"][0]["market_value"] -= .01
    assert val(report(writer, facts)["homepage"][0]["behavior"], "known_subtotal") == 400
    runtime(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    writer.upsert_trade_event(option("only", "open", 5, price=2))
    archive(tmp_path, raw_rows=[dict(contract(1), market_val="-100.01")])
    assert evaluate(writer)["homepage"][0]["behavior"]["known_subtotal"]["value"] is None


def test_rotated_native_book_survives_new_read_only_process(tmp_path, monkeypatch):
    writer = assigned(tmp_path)
    assert _collect(tmp_path, monkeypatch, [stock()]) == ["ok"]
    original = evaluate(writer)
    _rotate(tmp_path)
    assert _fresh_query(tmp_path) == original
    assert val(original["homepage"][0]["behavior"], "known_subtotal") == Decimal("-375.466667")


def mixed_archives(root):
    writer, facts = example(root, mixed=True)
    assigned(root, "HKD", writer=writer)
    period = EvaluationWindow("observation", START - 1, TICK)
    points = [point(t, cash, ("active", "SYNTH", 10, 10)) for t, cash in [(START - 1, 10000), (TICK, 754)]]
    history = statement(period, points, monitors={"SYNTH": True})
    history["physical_account_ref"] = evidence_digest(["futu", "REAL", EXTERNAL])
    facts.pop("physical_account_bindings")
    facts["strategy_pool_history"] = [history]
    facts["supplemental_valuation_marks"] = []
    archive(root, "start", at=START - 1, raw_rows=[stock(shares=10, price=74, total=740)])
    rows = [stock("HKD"), stock(shares=110, price=94, total="10339.95")]
    archive(root, "end", raw_rows=rows)
    return writer, facts, rows


@pytest.mark.parametrize("market", ["us", "hk"])
def test_currency_pages_strategy_and_allocated_capital_use_one_book(tmp_path, monkeypatch, market):
    config, clock = runtime(tmp_path, monkeypatch, market)
    writer, facts, rows = mixed_archives(tmp_path)
    evidence = tmp_path / "extras.json"
    evidence.write_text(json.dumps(facts))
    args = ["--account", "lx", "--config-key", market]
    evaluation = [*args, "--basis", "evaluation"]
    legacy = {basis: _cli([*args, "--period", "ytd", "--basis", basis])
              for basis in ("terminated", "cashflow", "opening_cohort")}
    req = {"basis": "evaluation", "account": "lx", "config_key": market}
    full = _cli([*evaluation, "--evidence-file", str(evidence)])
    assert full["quality"]["archive"]["status"] == "received"
    assert full["period"]["valuation_end_at_ms"] == TICK
    hk, usd = full["homepage"]
    delta = Decimal("153.954545")
    assert val(hk["behavior"], "known_subtotal") == Decimal("-375.466667")
    assert val(usd["earnings"], "net_pnl") == val(usd["behavior"], "net_pnl") == delta
    assert val(usd["capital_efficiency"], "allocated_return") == delta / 10740
    assert usd["trade_quality"]["current_profit_share"]["numerator"] == 2
    sub = {view: _cli([*evaluation, "--evidence-file", str(evidence), "--eval-view", view])
           for view in ("capital", "strategy", "cycle")}
    summary, = (row for row in details(sub["capital"], "allocation") if row["currency"] == "USD")
    assert hk["capital_efficiency"]["allocated_return"]["value"] is None
    assert (Decimal(summary["closing_equity"]), Decimal(summary["net_flow"])) == (Decimal("11093.95"), 0)
    assert Decimal(summary["excluded_active_pnl"]) == Decimal("199.995455")
    assert Decimal(summary["strategy_pnl"]) == delta
    with writer._connect() as conn:
        before = list(conn.iterdump())

    def check():
        clock.tick = NOW
        first, homes = _pages(req, full)
        assert first["next_cursor"] and [h["currency"] for h in homes] == ["HKD", "USD"]
        assert abs(val(homes[1]["behavior"], "known_subtotal") - delta) < Decimal(".00001")
        assert "划拨资金收益率" in control_screen(market, "/income lx 评价 资金").response_text
        for view, raw in sub.items():
            params = dict(req, eval_view=view)
            actual = []
            while True:
                tool, model = call_bot(params)
                assert tool["quality"]["input_digest"] == raw["quality"]["input_digest"]
                assert tool["rows"] == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(params)[0]["rows"]
                # Bot deliberately replaces order and lot identifiers with opaque references.
                for left, right in zip(tool["rows"], model["rows"], strict=True):
                    for name in ("currency", "strategy_pnl", "current_cycle_pnl", "closed_cycle_pnl", "net_pnl"):
                        assert left.get(name) == right.get(name)
                actual.extend(tool["rows"])
                if not model.get("next_cursor"):
                    break
                params["cursor"] = model["next_cursor"]
            assert len(actual) == len(raw["detail"]["rows"])
        clock.tick += 1000
        after, _ = call_bot(dict(req, cursor=first["next_cursor"]))
        assert after["period"] == first["period"]
        clock.tick = NOW
        for basis, old in legacy.items():
            assert _cli([*args, "--period", "ytd", "--basis", basis]) == old
        return first

    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    first = check()
    server = query_http.create_performance_query_server(config_key=market, config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        assert query_option_performance(req, url=url, token=TOKEN)[0] == full
        check()
    monkeypatch.delenv("OM_PERFORMANCE_SERVICE_URL")
    archive(tmp_path, "replacement", raw_rows=[rows[0], {**rows[1], "market_val": "10340.02"}],
            mutate=lambda _, book: book.update(revision=2))
    with pytest.raises(AgentToolError, match="cursor"):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call(dict(req, cursor=first["next_cursor"]))
    with writer._connect() as conn:
        assert list(conn.iterdump()) == before


def test_conflicting_independent_mark_cannot_override_book_or_expand_coverage(tmp_path, monkeypatch):
    runtime(tmp_path, monkeypatch)
    writer, facts, _ = mixed_archives(tmp_path)
    period = EvaluationWindow("observation", START - 1, TICK)
    facts["supplemental_valuation_marks"] = [price(StockInstrumentKey("SYNTH", "USD"), TICK, 101, period=period)]
    result = report(writer, facts, accounts=("lx",), period=period)
    usd = result["homepage"][1]
    assert usd["behavior"]["gap_counts"]["valuation_fact_conflict"] == 1
    assert val(usd["behavior"], "known_subtotal") == 254
    assert usd["capital_efficiency"]["allocated_return"]["value"] is None
    pre = evaluate(writer, period=EvaluationWindow("statement", START, TICK))["homepage"][1]
    assert val(pre["behavior"], "known_subtotal") == 254


def test_cut_and_partial_sale_conserve_both_lots_across_intervals(tmp_path, monkeypatch):
    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path)
    target = assigned_stock_lot_id_for_event("delivered-USD-0")
    writer.upsert_assigned_stock_event(direct_sale(22, shares=40, target_stock_lot_id=target))
    cut = START + 12 * DAY
    archive(tmp_path, "before-sale", at=cut, raw_rows=[stock()])
    archive(tmp_path, "after-sale", raw_rows=[stock(shares=260, price="92.362", total="24014.02")])
    first, last, whole = [evaluate(writer, period=EvaluationWindow("observation", a, b))
                          for a, b in ((START - 1, cut), (cut, TICK), (START - 1, TICK))]
    assert sum(val(r, "period_realized_pnl") for r in lots(whole)) == 160
    end = (Decimal("24014.02") * 160 / 260).quantize(Decimal(".000001"))
    assert val(whole["homepage"][0]["behavior"], "known_subtotal") == 400 + 160 + end - 15200
    for one, two, both in zip(lots(first), lots(last), lots(whole), strict=True):
        assert one["stock_lot_id"] == two["stock_lot_id"] == both["stock_lot_id"]
        assert val(one, "closing_signed_value") == val(two, "opening_signed_value")
        assert val(one, "period_stock_pnl") + val(two, "period_stock_pnl") == val(both, "period_stock_pnl")


def test_active_monitor_switch_uses_only_the_increment_even_with_a_recurring_fraction(tmp_path, monkeypatch):
    runtime(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    writer.upsert_trade_event(active("old", -2, 30, 100, symbol="SYNTH"))
    period = EvaluationWindow("observation", START - 1, TICK)
    events, points = [], []
    for idx, (at, count) in enumerate(((START - 1, 0), (START + DAY, 30), (START + 2 * DAY, 20),
                                        (START + 3 * DAY, 30), (TICK, 30))):
        archive(tmp_path, f"point-{idx}", at=at, raw_rows=[stock(shares=30, price=90, total="2700.01")])
        points.append(point(at, 20000, ("old", "SYNTH", 30, count)))
        if 0 < idx < 4:
            events.append({**PROOF, "kind": "monitor", "symbol": "SYNTH", "source_id": f"switch-{idx}",
                           "at_ms": at, "enabled": idx != 2,
                           "exits": [{"stock_lot_id": "old", "shares": 10}] if idx == 2 else []})
    hist = statement(period, points, events=events, monitors={"SYNTH": False})
    hist["physical_account_ref"] = evidence_digest(["futu", "REAL", EXTERNAL])
    facts = {"schema_version": "performance_evaluation_evidence.v1", "strategy_pool_history": [hist]}
    result = report(writer, facts, accounts=("lx",), period=period, eval_view="capital")
    assert [Decimal(r["net_flow"]) for r in details(result, "movement")] == [
        Decimal("2700.01"), Decimal("-900.003333"), Decimal("900.003333")]
    summary, = (r for r in details(result, "allocation") if r["currency"] == "USD")
    assert Decimal(summary["net_flow"]) == Decimal("2700.01")
    assert Decimal(summary["excluded_active_pnl"]) == Decimal(summary["strategy_pnl"]) == 0


def test_incomplete_allocation_book_does_not_bypass_portion_via_matching_supplemental_unit_price(tmp_path, monkeypatch):
    from src.application.performance.evaluation_custody import CustodyValuation, StockBookMark
    from src.application.performance.evaluation_inventory import assigned_stock_period_sources
    from src.application.ledger.read_only_evidence import open_performance_query_repo

    runtime(tmp_path, monkeypatch)
    writer = assigned(tmp_path, count=1)
    period = EvaluationWindow("observation", START - 1, TICK)
    snap = open_performance_query_repo(writer.db_path).read_evaluation_inputs(accounts=("lx",), broker="futu")
    mark = StockBookMark(Decimal("100"), Decimal("94"), Decimal("9400.02"))
    assert mark.needs_allocation and mark.unit_price == Decimal("94.0002")
    facts = {
        "schema_version": "performance_evaluation_evidence.v1",
        "supplemental_valuation_marks": [price(StockInstrumentKey("SYNTH", "USD"), TICK, "94.0002", period=period)],
    }
    monkeypatch.setattr(
        "src.application.performance.evaluation_inventory.endpoint_prices",
        lambda *_a, at, **_kw: {
            (("lx", "富途", "USD"), "SYNTH"): CustodyValuation(
                mark=None, candidates=(mark,), complete=False, conflict=False,
            )
        } if at == TICK else {},
    )
    inv = assigned_stock_period_sources(snap, facts, period=period, accounts=("lx",), broker="富途")
    lot, = inv["lots"]
    assert lot["closing_signed_value"]["value"] is None
    assert "book_mark_at_cutoff_missing" in lot["closing_signed_value"]["missing_reasons"]
