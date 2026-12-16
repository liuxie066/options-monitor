"""Integration checks for the physical delivery behind each evaluated cycle."""
import sqlite3
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import StockInstrumentKey
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_evaluation_phase1 import BATCH, DAY, END, SCOPE, START, example, option, report, val


def settlement(side, shares=100, target=None):
    row = {"side": side, "shares": shares, "price": "95" if side == "buy" else "100", "currency": "USD", "fees": "0",
           "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}}
    if target is not None:
        row["target_stock_lot_id"] = target
    return row


def called_away(tmp_path, *, target=None, shares=100, with_puts=True, settlement_time=None):
    writer = SQLiteOptionPositionsRepository(tmp_path / "synthetic.sqlite3")
    if with_puts:
        writer.upsert_trade_event(option("put", "open", 1, contracts=2, price="2"))
        for event, day in (("assignment", 9), ("assignment2", 10)):
            writer.upsert_trade_event(option(event, "assignment", day, target="put", settlement=settlement("buy")))
    writer.upsert_trade_event(option("cc", "open", 12, option_type="call", strike="100", price="1"))
    writer.upsert_trade_event(option("called", "assignment", 22, option_type="call", strike="100", target="cc",
        settlement={**settlement("sell", shares, target), **(settlement_time or {})} if shares else None))
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": name,
                                            "delivery_shares_per_contract": 100} for name in ("put", "cc")],
             "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True, "covered_kinds": ["dividend"],
                "status": "completeness_proven", "start_at_ms": START, "end_exclusive_at_ms": END + 1}],
             "supplemental_valuation_marks": [{**SCOPE, "fact_id": "end", "effective_at_ms": END, "price": "94",
                "instrument_key": StockInstrumentKey("SYNTH", "USD").instrument_key, "price_basis": "broker_book"}]}
    return writer, facts


@pytest.mark.parametrize("target", [None, "missing", BATCH])
def test_two_put_deliveries_require_identified_stock_for_call_sale(tmp_path, target):
    writer, facts = called_away(tmp_path, target=target)
    result = report(writer, facts, eval_view="cycle")
    home, = result["homepage"]
    earnings, quality = home["earnings"], home["trade_quality"]
    inventory = result["accounting"]["contributions"]["assigned_stock"]
    assert len(inventory["lots"]) == 2
    assert val(result["accounting"]["contributions"]["option"]["by_currency"], "USD") == 500
    if target == BATCH:
        assert val(earnings, "net_pnl") == 900
        assert sorted(r["shares_remaining"] for r in inventory["lots"]) == [0, 100]
        assert quality["closed_n"] == 2 and quality["open_n"] == 1 and quality["pending_n"] == 0
        assert sum(val(r, "closed_cycle_pnl") for r in result["detail"]["rows"] if r["status"] == "completed") == 800
    else:
        assert inventory["reviews"] and earnings["net_pnl"]["value"] is None
        assert val(earnings, "verified_subtotal") == 500
        assert all(r["period_stock_pnl"]["value"] is None for r in inventory["lots"])
        assert quality["closed_n"] == quality["open_n"] == 0 and quality["pending_n"] == 3
        assert {r["status"] for r in result["detail"]["rows"]} == {"pending"}


@pytest.mark.parametrize("shares", [None, 150])
def test_call_delivery_missing_or_against_terms_never_wins(tmp_path, shares):
    writer, facts = called_away(tmp_path, with_puts=False, shares=shares)
    result = report(writer, facts, eval_view="cycle")
    home, = result["homepage"]
    assert val(home["earnings"], "verified_subtotal") == 100 and home["earnings"]["net_pnl"]["value"] is None
    assert home["trade_quality"]["pending_n"] == 1 and home["trade_quality"]["closed_n"] == 0
    assert result["detail"]["rows"][0]["status"] == "pending"


@pytest.mark.parametrize("day", [5, 15, 26])
def test_dividend_entitlement_must_be_held_but_settlement_may_follow_sale(tmp_path, day):
    writer, facts = called_away(tmp_path, target=BATCH)
    income = facts["corporate_actions_and_income"]
    income.extend([{**SCOPE, "kind": "dividend_entitlement", "stock_lot_id": BATCH, "entitlement_id": "d1",
                    "net_amount_verified": True, "net_amount": "23", "at_ms": START + day * DAY},
                   {**SCOPE, "kind": "dividend_payment", "stock_lot_id": BATCH, "entitlement_id": "d1",
                    "net_amount_verified": True, "net_amount": "23", "at_ms": START + 29 * DAY}])
    result = report(writer, facts, eval_view="cycle")
    earnings = result["homepage"][0]["earnings"]
    stock = next(l for l in result["accounting"]["contributions"]["assigned_stock"]["lots"] if l["stock_lot_id"] == BATCH)
    if day == 15:
        assert val(earnings, "net_pnl") == 923 and val(stock, "cycle_income_pnl") == 23
        assert val(next(r for r in result["detail"]["rows"] if BATCH in r["stock_lot_ids"]), "closed_cycle_pnl") == 723
    else:
        assert earnings["net_pnl"]["value"] is None and val(earnings, "verified_subtotal") == 900
        assert "dividend_right_outside_holding" in earnings["net_pnl"]["missing_reasons"]
        assert val(stock, "cycle_income_pnl") == 0


@pytest.mark.parametrize("symbol", ["OUT", "SYNTH"])
@pytest.mark.parametrize("owner", ["other", None])
def test_long_call_exercise_stock_inherits_proven_other_owner_only(tmp_path, symbol, owner):
    writer, facts = example(tmp_path, mixed=True)
    writer.upsert_trade_event(option("outside", "open", 1, option_type="call", side="long", symbol=symbol,
                                     strategy=owner, price="1"))
    writer.upsert_trade_event(option("exercise", "exercise", 5, option_type="call", side="long", symbol=symbol,
                                     target="outside", settlement=settlement("buy")))
    result = report(writer, facts, eval_view="trade")
    home, = result["homepage"]
    related = [r for r in result["detail"]["rows"] if r.get("stock_lot_id") == assigned_stock_lot_id_for_event("exercise")]
    assert len(related) == 2
    if owner == "other":
        assert all(r["attribution"] == "excluded" for r in related)
        assert val(home["earnings"], "net_pnl") == 154 and val(home["capital_efficiency"], "full_period_average") == 6300
    else:
        assert all(r["intent"]["attribution"] == "pending" for r in related)
        assert all(r["strategy"] == "long_call" and r["attribution"] == "verified" for r in related)
        if symbol == "SYNTH":
            assert val(home["earnings"], "net_pnl") == 154 - 100 - 100
        else:
            assert home["earnings"]["net_pnl"]["value"] is None and val(home["earnings"], "verified_subtotal") == 54
    assert val(result["accounting"]["equity"]["accounts"][0], "net_pnl") == 354


@pytest.mark.parametrize("condition", ["old", "void", "current"])
def test_bad_terms_only_block_the_effective_delivery_they_describe(tmp_path, condition):
    writer, facts = example(tmp_path, mixed=True)
    opened = option("prev", "open", -12, price="1", symbol="OUT")
    writer.upsert_trade_event(opened)
    if condition == "void":
        assignment = option("revoked", "assignment", -11, symbol="OUT", target="prev", settlement=settlement("buy"))
        writer.upsert_trade_event(assignment)
        writer.upsert_trade_event(replace(assignment, event_type="void", event_id="cancel", target_event_id="revoked",
            event_time_ms=END - 1, target_lot_id=None, contracts=0, price=0, raw_payload={}))
    writer.upsert_trade_event(option("bought-back", "close", -10, target="prev", symbol="OUT", price=".40"))
    if condition == "current":
        facts["settlement_confirmations"][0]["delivery_shares_per_contract"] = -1
    else:
        facts["settlement_confirmations"].append({**SCOPE, "kind": "contract_terms", "source_trade_event_id": "prev",
                                                    "delivery_shares_per_contract": -1})
    result = report(writer, facts)
    home, = result["homepage"]
    assert Decimal(result["accounting"]["equity"]["accounts"][0]["net_pnl"]["value"]) == 354
    if condition == "current":
        assert home["earnings"]["net_pnl"]["value"] is None and val(home["earnings"], "verified_subtotal") == 254
        assert home["capital_efficiency"]["full_period_average"]["value"] is None
    else:
        assert val(home["earnings"], "net_pnl") == 154 and val(home["capital_efficiency"], "full_period_average") == 6300


@pytest.mark.parametrize(("day", "known"), [(15, 523), (23, 500)])
def test_unallocated_sale_blocks_only_subsequent_dividend_rights_and_recovery(tmp_path, day, known):
    writer, facts = called_away(tmp_path)
    facts["corporate_actions_and_income"].append({**SCOPE, "kind": "dividend_entitlement", "stock_lot_id": BATCH,
        "entitlement_id": "d", "net_amount_verified": True, "net_amount": "23", "at_ms": START + day * DAY})
    result = report(writer, facts)
    income = result["homepage"][0]["earnings"]
    assert val(income, "verified_subtotal") == known and income["net_pnl"]["value"] is None
    path = result["analysis"]["trade_quality"]["details"]["stock_and_csp_breakeven"]
    assert len(path) == 2 and all(x["stock_current_breakeven"]["value"] is None for x in path)
    later = report(writer, facts, period=EvaluationWindow("statement", START + DAY * 23, END), eval_view="cycle")
    quality = later["homepage"][0]["trade_quality"]
    assert not later["detail"]["rows"] and not quality["pending_n"]
    assert sum(r["historical_unresolved_n"] for r in quality["cycles"]) >= 2


def direct_sale(day=29, **extra):
    return {"stock_event_id": "direct", "event_type": "sale", "account": "lx", "broker": "富途", "symbol": "SYNTH",
            "side": "sell", "currency": "USD", "shares": 100, "price": "99", "fees": "0", "trade_time_ms": START + day * DAY,
            "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}, **extra}


def entitlement(day):
    return {**SCOPE, "kind": "dividend_entitlement", "stock_lot_id": BATCH, "entitlement_id": "d",
            "net_amount_verified": True, "net_amount": "23", "at_ms": START + day * DAY + 5000}


@pytest.mark.parametrize("target", [None, "missing", "uncollected"])
def test_direct_sale_uncertainty_is_shared_by_rights_occupation_and_cycles(tmp_path, target):
    writer, facts = example(tmp_path, mixed=True)
    if target == "uncollected":
        # A read-only historical snapshot can have option trades but no stock sales table.
        path = tmp_path / "trades-only.sqlite3"
        with writer._connect() as source, sqlite3.connect(path) as dest:
            dest.execute(source.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='trade_events'").fetchone()[0])
            rows = source.execute("SELECT * FROM trade_events").fetchall()
            dest.executemany("INSERT INTO trade_events VALUES (" + ",".join("?" for _ in rows[0]) + ")", rows)
        writer = SimpleNamespace(db_path=path)
    else:
        writer.upsert_assigned_stock_event(direct_sale(**({"target_stock_lot_id": target} if target else {})))
    facts["corporate_actions_and_income"].append(entitlement(29))
    result = report(writer, facts, eval_view="cycle")
    home, = result["homepage"]
    earnings, quality = home["earnings"], home["trade_quality"]
    assert val(earnings, "verified_subtotal") == 254 and earnings["net_pnl"]["value"] is None
    stock, = result["accounting"]["contributions"]["assigned_stock"]["lots"]
    assert stock["unresolved_sale_at_ms"] == START + (20 if target == "uncollected" else 29) * DAY
    assert stock["period_realized_pnl"]["value"] is None and stock["cycle_income_pnl"]["value"] is None
    assert "dividend_stock_allocation_unverified" in stock["period_income_pnl"]["missing_reasons"]
    if target == "uncollected":
        assert "stock_sale_events_uncollected" in stock["period_stock_pnl"]["missing_reasons"]
    assert (quality["pending_n"], quality["open_n"], quality["closed_n"]) == (1, 0, 1)
    assert home["capital_efficiency"]["full_period_average"]["value"] is None
    path, = result["analysis"]["trade_quality"]["details"]["stock_and_csp_breakeven"]
    assert path["stock_current_breakeven"]["value"] is None
    facts["corporate_actions_and_income"][-1] = entitlement(27)
    earlier = report(writer, facts)["homepage"][0]
    assert val(earlier["earnings"], "verified_subtotal") == (254 if target == "uncollected" else 277)


@pytest.mark.parametrize("sale", [direct_sale(19), direct_sale(30), direct_sale(symbol="UNRELATED"),
                                  direct_sale(account="sy"), direct_sale(broker="longbridge"), direct_sale(currency="HKD"),
                                  direct_sale(target_stock_lot_id=BATCH)])
def test_direct_sale_only_affects_the_relevant_inventory_interval(tmp_path, sale):
    writer, facts = example(tmp_path, mixed=True)
    writer.upsert_assigned_stock_event(sale)
    facts["corporate_actions_and_income"].append(entitlement(27))
    if sale.get("target_stock_lot_id"):
        writer.upsert_assigned_stock_event(direct_sale(stock_event_id="late", trade_time_ms=START + 29 * DAY + 100))
    home, = report(writer, facts)["homepage"]
    assert val(home["earnings"], "net_pnl") == (677 if sale.get("target_stock_lot_id") else 177)


@pytest.mark.parametrize("currency", ["usd", None])
def test_stock_sale_review_uses_the_projectors_broker_and_currency_aliases(tmp_path, currency):
    writer, facts = example(tmp_path, mixed=True)
    writer.upsert_assigned_stock_event(direct_sale(broker="futu", currency=currency))
    facts["corporate_actions_and_income"].append(entitlement(29))
    home, = report(writer, facts, broker="futu")["homepage"]
    assert home["earnings"]["net_pnl"]["value"] is None and val(home["earnings"], "verified_subtotal") == 254
    assert home["trade_quality"]["pending_n"] == 1


@pytest.mark.parametrize("field", ["event_time_ms", "trade_time_ms"])
@pytest.mark.parametrize("target", [None, BATCH])
def test_stock_delivery_date_bounds_the_inventory_gap_not_the_option_close(tmp_path, target, field):
    writer, facts = called_away(tmp_path, target=target, settlement_time={field: START + 25 * DAY})
    facts["corporate_actions_and_income"].append(entitlement(23))
    cutoff = START + 24 * DAY
    marks = facts["supplemental_valuation_marks"]
    marks.append({**marks[0], "fact_id": "interim", "effective_at_ms": cutoff})
    interim = report(writer, facts, period=EvaluationWindow("statement", START, cutoff))
    assert all("unresolved_sale_at_ms" not in s for s in interim["accounting"]["contributions"]["assigned_stock"]["lots"])
    home, = interim["homepage"]
    assert val(home["earnings"], "verified_subtotal") == 323
    assert home["trade_quality"]["open_n"] == 2 and home["trade_quality"]["pending_n"] == 1
    assert "assigned_stock_delivery_unverified" in home["earnings"]["net_pnl"]["missing_reasons"]
    final = report(writer, facts)
    inv = final["accounting"]["contributions"]["assigned_stock"]
    earnings = final["homepage"][0]["earnings"]
    if target:
        assert val(earnings, "net_pnl") == 923
        assert inv["sales"][0]["event_at"] == START + 25 * DAY
    else:
        assert val(earnings, "verified_subtotal") == 523 and earnings["net_pnl"]["value"] is None
        assert {s["unresolved_sale_at_ms"] for s in inv["lots"]} == {START + 25 * DAY}
        facts["corporate_actions_and_income"][-1] = entitlement(25)
        assert val(report(writer, facts)["homepage"][0]["earnings"], "verified_subtotal") == 500


def test_earlier_verified_right_survives_a_later_unverified_right_on_the_same_batch(tmp_path):
    writer, facts = example(tmp_path, mixed=True)
    writer.upsert_assigned_stock_event(direct_sale())
    before = entitlement(27)
    after = {**entitlement(29), "entitlement_id": "after", "net_amount": "46"}
    facts["corporate_actions_and_income"].extend([before, after, before])
    facts["supplemental_fx_rates"] = [{"fact_id": "right-rate", "base_currency": "USD", "quote_currency": "CNY",
        "rate": "7", "rate_kind": "spot", "effective_at_ms": before["at_ms"], "observed_at_ms": before["at_ms"],
        "source": "broker_book", "source_id": "fx", "evidence_refs": ["synthetic"]}]

    def read():
        result = report(writer, facts, eval_view="trade")
        earnings = result["homepage"][0]["earnings"]
        assert earnings["net_pnl"]["value"] is None and earnings["net_pnl_cny"]["value"] is None
        assert earnings["components"]["dividend"]["value"] is None
        return earnings

    earnings = read()
    assert val(earnings, "verified_subtotal") == 277 and val(earnings, "verified_subtotal_cny") == 161
    facts["corporate_actions_and_income"].reverse()
    facts.pop("supplemental_fx_rates")
    earnings = read()
    assert val(earnings, "verified_subtotal") == 277 and earnings["verified_subtotal_cny"]["value"] is None
    after["entitlement_id"] = before["entitlement_id"]
    assert val(read(), "verified_subtotal") == 254


@pytest.mark.parametrize("invalid_target", ["cleared", "future"])
def test_direct_sale_target_must_be_eligible_when_the_trade_occurred(tmp_path, invalid_target):
    writer, facts = example(tmp_path, mixed=True)
    if invalid_target == "cleared":
        writer.upsert_trade_event(option("old-put", "open", -10, price="1"))
        writer.upsert_trade_event(option("old-assignment", "assignment", -9, target="old-put", settlement=settlement("buy")))
        old = assigned_stock_lot_id_for_event("old-assignment")
        writer.upsert_assigned_stock_event(direct_sale(-1, stock_event_id="cleared", target_stock_lot_id=old))
        target, sale_day, uncertain = old, 29, BATCH
        facts["corporate_actions_and_income"].append(entitlement(29))
    else:
        writer, facts = called_away(tmp_path / "future", target=assigned_stock_lot_id_for_event("assignment2"))
        target, sale_day, uncertain = assigned_stock_lot_id_for_event("assignment2"), 9, BATCH
    writer.upsert_assigned_stock_event(direct_sale(sale_day, target_stock_lot_id=target, trade_time_ms=START + sale_day * DAY + 1))
    result = report(writer, facts, eval_view="trade")
    inv = result["accounting"]["contributions"]["assigned_stock"]
    assert any(x["status"] == "source_conflict" for x in inv["reviews"])
    assert {s["stock_lot_id"] for s in inv["lots"] if s.get("unresolved_sale_at_ms")} == {uncertain}
    home, = result["homepage"]
    assert home["earnings"]["net_pnl"]["value"] is None
    assert home["capital_efficiency"]["full_period_average"]["value"] is None
    quality = home["trade_quality"]
    assert quality["pending_n"] == 1 and quality["open_n"] == 0
    if invalid_target == "cleared":
        assert val(home["earnings"], "verified_subtotal") == 254 and quality["closed_n"] == 1
    else:
        assert val(home["earnings"], "verified_subtotal") == 1000 and quality["closed_n"] == 2


def test_same_entitlement_conflict_is_checked_before_cycle_cutoff(tmp_path):
    writer, facts = example(tmp_path, mixed=True)
    writer.upsert_assigned_stock_event(direct_sale(price="92.90", target_stock_lot_id=BATCH))
    rows = facts["corporate_actions_and_income"]
    rows.extend([entitlement(27), {**entitlement(29), "net_amount": "46"}])
    for _ in range(2):
        result = report(writer, facts, eval_view="cycle")
        home, = result["homepage"]
        assert val(home["earnings"], "verified_subtotal") == 44
        stock, = result["accounting"]["contributions"]["assigned_stock"]["lots"]
        assert "dividend_right_conflict" in stock["cycle_income_pnl"]["missing_reasons"]
        cycle, = [r for r in result["detail"]["rows"] if r["strategy"] == "csp"]
        assert cycle["status"] == "pending" and cycle["closed_cycle_pnl"]["value"] is None
        group = next(g for g in home["trade_quality"]["cycles"] if g["strategy"] == "csp")
        assert group["wins"] == group["sample_n"] == 0 and group["pending_n"] == 1
        rows.reverse()
    rows[-1]["entitlement_id"] = "distinct"
    result = report(writer, facts, eval_view="cycle")
    csp = next(r for r in result["detail"]["rows"] if r["strategy"] == "csp")
    assert csp["status"] == "completed" and val(csp, "closed_cycle_pnl") == 10


def spot(at, rate, name):
    return {"fact_id": name, "base_currency": "USD", "quote_currency": "CNY", "rate": str(rate), "rate_kind": "spot",
            "effective_at_ms": at, "observed_at_ms": at, "source": "broker_book", "source_id": name,
            "evidence_refs": ["synthetic"]}


def test_one_dividend_identity_cannot_pay_in_two_statements(tmp_path):
    writer, facts = example(tmp_path, mixed=True)
    split = START + 29 * DAY
    claims = [entitlement(28), entitlement(29)]
    facts["corporate_actions_and_income"].extend(claims)
    facts["supplemental_fx_rates"] = [spot(r["at_ms"], i + 7, f"fx-{i}") for i, r in enumerate(claims)]
    marks = facts["supplemental_valuation_marks"]
    marks.append({**marks[-1], "fact_id": "split", "effective_at_ms": split})
    for left, right in ((START, split), (split, END), (START, END)):
        result = report(writer, facts, period=EvaluationWindow("statement", left, right), eval_view="trade")
        income = next(r for r in result["detail"]["rows"] if r["source_kind"] == "dividend")
        assert "dividend_right_conflict" in income["value"]["missing_reasons"]
        assert income["cny"]["value"] is None and income["value"]["value"] is None
    before = report(writer, facts, period=EvaluationWindow("statement", START, START + 28 * DAY), eval_view="trade")
    income = next(r for r in before["detail"]["rows"] if r["source_kind"] == "dividend")
    assert val(income, "value") == 0


def delayed_receipt(tmp_path, field="event_time_ms", fee=0, *, conversion_day=None):
    writer = SQLiteOptionPositionsRepository(tmp_path / "delayed.sqlite3")
    purchase = {**settlement("buy"), field: START + 25 * DAY, "fees": str(fee),
                "fee_provenance": {"basis": "actual", "amount": str(fee), "source": "synthetic"}}
    writer.upsert_trade_event(option("put", "open", 10, price="2"))
    assigned = option("assignment", "assignment", 20, target="put", settlement=purchase)
    if conversion_day:
        from datetime import datetime, timezone
        from src.application.cash_conversion import attach_trade_event_cash_conversions
        instant = START + conversion_day * DAY
        converted = attach_trade_event_cash_conversions(replace(assigned, event_time_ms=instant),
            fx_payload={"rates": {"USDCNY": 7 if conversion_day == 25 else 6},
                        "timestamp": datetime.fromtimestamp(instant / 1000, timezone.utc).isoformat()},
            observed_at_ms=instant + 1)
        assigned = replace(assigned, raw_payload=converted.raw_payload)
    writer.upsert_trade_event(assigned)
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": "put",
                                            "delivery_shares_per_contract": 100}],
             "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True, "covered_kinds": ["dividend"],
                "status": "completeness_proven", "start_at_ms": START, "end_exclusive_at_ms": END + 1}],
             "supplemental_valuation_marks": [{**SCOPE, "fact_id": "end", "effective_at_ms": END, "price": "94",
                "instrument_key": StockInstrumentKey("SYNTH", "USD").instrument_key, "price_basis": "broker_book"}],
             "supplemental_fx_rates": [spot(START + day * DAY, rate, f"fx-{day}") for day, rate in
                                       [(10, 7), (20, 6), (30, 7), (25, 7)]]}
    return writer, facts


@pytest.mark.parametrize("field", ["event_time_ms", "trade_time_ms"])
@pytest.mark.parametrize("fee", [0, 3])
def test_stock_principal_and_fees_translate_on_physical_receipt(tmp_path, field, fee):
    writer, facts = delayed_receipt(tmp_path, field, fee)
    for start, expected in ((START, 100 - fee), (START + 24 * DAY, -100 - fee)):
        result = report(writer, facts, period=EvaluationWindow("statement", start, END), eval_view="trade")
        earnings = result["homepage"][0]["earnings"]
        assert val(earnings, "net_pnl") == expected and val(earnings, "net_pnl_cny") == expected * 7
        stock = next(r for r in result["detail"]["rows"] if r["source_kind"] == "stock")
        assert stock["cny"]["fact_ids"] == ["fx-25", "fx-30"]
    facts["supplemental_fx_rates"].pop()
    result = report(writer, facts, eval_view="trade")
    earnings = result["homepage"][0]["earnings"]
    assert val(earnings, "net_pnl") == 100 - fee and earnings["net_pnl_cny"]["value"] is None
    stock = next(r for r in result["detail"]["rows"] if r["source_kind"] == "stock")
    assert stock["cny"]["missing_at_ms"] == [START + 25 * DAY]


@pytest.mark.parametrize("conversion_day", [20, 25])
def test_observed_stock_conversion_must_match_receipt_time(tmp_path, conversion_day):
    writer, facts = delayed_receipt(tmp_path, fee=3, conversion_day=conversion_day)
    result = report(writer, facts, eval_view="trade")
    earnings = result["homepage"][0]["earnings"]
    assert val(earnings, "net_pnl") == 97
    stock = next(r for r in result["detail"]["rows"] if r["source_kind"] == "stock")
    if conversion_day == 20:
        assert earnings["net_pnl_cny"]["value"] is None and "cash_conversion_invalid" in stock["cny"]["missing_reasons"]
    else:
        assert val(earnings, "net_pnl_cny") == 679
        assert len([ref for ref in stock["cny"]["fact_ids"] if ref.startswith("cashfx_")]) == 2


def test_conflict_cannot_hide_an_independent_verified_dividend_or_change_its_rate(tmp_path):
    writer, facts = example(tmp_path, mixed=True)
    separate = {**entitlement(26), "entitlement_id": "distinct", "net_amount": "7"}
    facts["corporate_actions_and_income"].extend([entitlement(27), entitlement(29), separate, separate])
    facts["supplemental_fx_rates"] = [spot(separate["at_ms"], 7, "separate-rate")]
    for _ in range(2):
        earnings = report(writer, facts)["homepage"][0]["earnings"]
        assert earnings["net_pnl"]["value"] is None and "dividend_right_conflict" in earnings["net_pnl"]["missing_reasons"]
        assert val(earnings, "verified_subtotal") == 161 and val(earnings, "verified_subtotal_cny") == 49
        facts["corporate_actions_and_income"].reverse()
