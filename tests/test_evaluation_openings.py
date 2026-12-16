"""Period economics partitioned by the first opening, never by a settlement or strategy label."""
import pytest

from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import OptionInstrumentKey, StockInstrumentKey
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_evaluation_attribution import PERIOD, decision_case
from test_evaluation_behavior import by_behavior
from test_evaluation_inventory_proof import direct_sale, entitlement, settlement
from test_evaluation_phase1 import BATCH, DAY, END, SCOPE, START, example, option, report, val


def parts(view):
    groups = view["by_opening"]
    for key in ("lots", "contracts", "open_lots", "open_contracts", "sources", "missing_sources",
                "missing_lots", "unverified_execution_lots"):
        assert sum(part[key] for part in groups.values()) == view[key], key
    known = [val(part, "known_subtotal") for part in groups.values() if part["known_subtotal"]["value"] is not None]
    if known:
        assert sum(known) == val(view, "known_subtotal")
    else:
        assert view["known_subtotal"]["value"] is None
    return groups["new"], groups["carry_in"]


def period_window(mode):
    after = int(mode == "observation")
    return EvaluationWindow(mode, START - after, END - after)


def mark(period, key, price, end=False):
    return {**SCOPE, "fact_id": f"valuation-{key}-{end}", "balance_boundary": period.balance_boundary,
            "effective_at_ms": period.valuation_end_at_ms if end else period.valuation_open_at_ms,
            "instrument_key": key, "price_basis": "broker_book", "price": str(price)}


@pytest.mark.parametrize("mode", ["statement", "observation"])
@pytest.mark.parametrize("price", [3, None])
def test_carry_changes_roll_opening_and_other_income_are_disjoint(tmp_path, mode, price):
    period = period_window(mode)
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    old = option("prior", "open", -4, price="5")
    for event in (old, option("exit", "close", 0, price="1", target="prior"),
                  option("current", "open", 0, price="2", expiration="2026-11-27", strategy=None),
                  option("close", "close", 29, price="1", expiration="2026-11-27", target="current"),
                  option("future", "open", 30, price="20")):
        writer.upsert_trade_event(event)
    key = OptionInstrumentKey.from_contract_key(old.contract_key, currency="USD", multiplier=old.multiplier)
    orphan = {**SCOPE, "kind": "interest", "fact_id": "separate", "amount_verified": True, "net_amount": "17",
              "at_ms": START + 100, "recognition": "booked", "source_open_event_id": "missing",
              "policy_allowed": True, "attribution_verified": True, "already_included": False}
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "corporate_actions_and_income": [orphan, dict(orphan)],
             "supplemental_valuation_marks": [mark(period, key.instrument_key, price)] if price else [],
             "roll_step_links": [{"open_event_id": "current", "close_event_id": "exit",
                                  "fact_id": "link", "evidence_refs": ["test"]}]}
    result = report(writer, facts, period=period, eval_view="trade")
    view = result["homepage"][0]["behavior"]
    current, prior = parts(view)
    assert view["lots"] == view["contracts"] == 2 and view["sources"] == 3
    assert val(current, "net_pnl") == 100 and current["missing_lots"] == 0
    unlinked = view["by_opening"]["unlinked"]
    assert unlinked["sources"] == 1 and val(unlinked, "withheld_amount") == 17
    assert unlinked["known_subtotal"]["value"] is view["net_pnl"]["value"] is None
    assert val(view, "known_subtotal") == (300 if price else 100)
    assert {r["opening_group"] for r in result["detail"]["rows"]} == {"new", "carry_in", "unlinked"}
    carry, = [r for r in result["detail"]["rows"] if r["opening_group"] == "carry_in"]
    assert val(carry, "realized") == 400
    if price:
        assert val(prior, "net_pnl") == 200 and prior["gap_counts"] == {}
    else:
        assert prior["known_subtotal"]["value"] is None
        assert prior["gap_counts"] == {"opening_option_price_missing": 1}
        assert carry["missing_price_at"] == ["opening"]
    facts["corporate_actions_and_income"] = []
    clean = report(writer, facts, period=period, eval_view="behavior")
    direction, = clean["detail"]["rows"]
    assert set(direction["by_opening"]) == {"new", "carry_in"}
    if price:
        assert val(direction, "net_pnl") == 300
    else:
        assert direction["net_pnl"]["value"] is None
    assert parts(direction) == (current, prior)


@pytest.mark.parametrize("mode", ["statement", "observation"])
@pytest.mark.parametrize("missing", [False, True])
def test_carried_assigned_stock_sale_fee_remaining_dividend_and_new_cc(tmp_path, mode, missing):
    period = period_window(mode)
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    for event in (option("prior", "open", -12, price="5"),
                  option("assignment", "assignment", -5, target="prior", settlement=settlement("buy")),
                  option("call", "open", 0, option_type="call", strike="100", price="1", fee="1"),
                  option("close", "close", 5, option_type="call", strike="100", price=".4", target="call", fee="2")):
        writer.upsert_trade_event(event)
    writer.upsert_assigned_stock_event(direct_sale(12, target_stock_lot_id=BATCH, shares=50, fees="2",
        fee_provenance={"basis": "actual", "amount": "2", "source": "synthetic"}))
    key = StockInstrumentKey("SYNTH", "USD").instrument_key
    coverage = {**SCOPE, "kind": "coverage", "all_stock_lots": True, "covered_kinds": ["dividend"],
                "status": "completeness_proven", "start_at_ms": START - 30 * DAY, "end_exclusive_at_ms": END + 1}
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "corporate_actions_and_income": [coverage, entitlement(2)],
             "supplemental_valuation_marks": [mark(period, key, 94, True)] + ([] if missing else [mark(period, key, 96)]),
             "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": name,
                                            "delivery_shares_per_contract": 100} for name in ("prior", "call")]}
    result = report(writer, facts, period=period, eval_view="trade")
    view = result["homepage"][0]["behavior"]
    current, prior = parts(view)
    assert view["lots"] == 2 and current["contracts"] == prior["contracts"] == 1
    assert val(current, "net_pnl") == 57
    assert prior["open_contracts"] == 0 and prior["sources"] == 2
    assert {r["source_kind"]: r["opening_group"] for r in result["detail"]["rows"]} == {
        "stock": "carry_in", "dividend": "carry_in", "option": "new"}
    assert val(view["components"]["dividend"], "net_pnl") == 23
    if missing:
        assert prior["gap_counts"] == {"opening_stock_price_missing": 1}
        assert val(prior, "known_subtotal") == 23 and prior["net_pnl"]["value"] is None
        assert val(view, "known_subtotal") == 80 and view["net_pnl"]["value"] is None
    else:
        # 50 x (99 - 96) - 2 + 50 x (94 - 96) = 48. No old premium, strike cash or CC proceeds here.
        assert val(prior, "net_pnl") == 71
        assert val(view, "net_pnl") == 128
        assert val(view["components"]["stock"], "net_pnl") == 48


def test_different_currencies_and_overlapping_endpoints_are_counted_per_opening(tmp_path):
    writer, facts = example(tmp_path, mixed=True, extra=True)
    writer.upsert_trade_event(option("past", "open", -1, symbol="00700", currency="HKD", price="1", contracts=2))
    writer.upsert_trade_event(option("today", "open", 0, symbol="00941", currency="HKD", price="2", contracts=3))
    writer.upsert_trade_event(option("sell", "close", 10, symbol="00941", currency="HKD", target="today", price="1", contracts=2))
    result = report(writer, facts, eval_view="gaps")
    homes = {r["currency"]: r for r in result["homepage"]}
    usd, hkd = (homes[c]["behavior"] for c in ("USD", "HKD"))
    new, old = parts(usd)
    assert val(new, "net_pnl") == 184 and old["sources"] == old["lots"] == 0
    assert old["known_subtotal"]["value"] is old["net_pnl"]["value"] is None
    assert old["net_pnl"]["status"] == "not_applicable"
    assert val(by_behavior(homes["USD"])["sell_put"]["by_opening"]["new"], "net_pnl") == 127
    new, old = parts(hkd)
    assert (hkd["lots"], hkd["contracts"], hkd["open_contracts"], hkd["missing_lots"]) == (2, 5, 3, 2)
    assert hkd["missing_sources"] == 2 and hkd["gap_counts"] == {
        "closing_option_price_missing": 2, "opening_option_price_missing": 1}
    assert old["missing_sources"] == old["missing_lots"] == 1 and old["contracts"] == 2
    assert new["contracts"] == 3 and new["open_contracts"] == 1
    assert {r["opening_group"]: r["missing_price_at"] for r in result["detail"]["rows"] if r["currency"] == "HKD"} == {
        "new": ["closing"], "carry_in": ["opening", "closing"]}


def test_split_strategy_uses_the_unsplit_opening_and_original_source(tmp_path):
    writer, facts = decision_case(tmp_path, count=2)
    facts["strategy_attribution_links"][0]["contracts"] = 1
    result = report(writer, facts, period=PERIOD, eval_view="trade")
    current, old = parts(result["homepage"][0]["behavior"])
    assert (current["lots"], current["contracts"], current["sources"], old["sources"]) == (1, 2, 1, 0)
    rows = result["detail"]["rows"]
    assert [r["opening_group"] for r in rows] == ["new"]
    assert [r["contracts"] for r in rows[0]["intent"]["allocations"]] == [1, 1]
    assert sum(r["contracts"] for r in rows) == 2
    assert sum(val(r, "value") for r in rows) == val(current, "net_pnl") == 60


@pytest.mark.parametrize("alternative", ["same", "other", "different_amount"])
def test_one_income_source_can_suspend_two_openings_but_is_counted_only_once(tmp_path, alternative):
    period = period_window("statement")
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    old = option("old", "open", -5, price="5")
    for event in (old, option("exit", "close", 0, price="1", target="old"),
                  option("new", "open", 1, option_type="call", strike="100", price="2"),
                  option("end", "close", 5, option_type="call", strike="100", price="1", target="new")):
        writer.upsert_trade_event(event)
    key = OptionInstrumentKey.from_contract_key(old.contract_key, currency="USD", multiplier=100)
    claim = {**SCOPE, "kind": "interest", "fact_id": "earned", "amount_verified": True, "net_amount": "3",
             "at_ms": START + DAY * 3, "recognition": "booked", "source_open_event_id": "old",
             "policy_allowed": True, "attribution_verified": True, "already_included": False}
    other = {**claim, "source_open_event_id": "new" if alternative == "other" else "old",
             "net_amount": "5" if alternative == "different_amount" else "3"}
    for claims in ([claim, other], [other, claim, other]):
        facts = {"schema_version": "performance_evaluation_evidence.v1",
                 "corporate_actions_and_income": claims,
                 "supplemental_valuation_marks": [mark(period, key.instrument_key, 3)]}
        result = report(writer, facts, period=period, eval_view="trade")
        view = result["homepage"][0]["behavior"]
        current, prior = parts(view)
        assert view["sources"] == 3 and sum(b["sources"] for b in view["by_behavior"]) == 3
        if alternative == "same":
            assert val(view, "net_pnl") == 303 and view["missing_sources"] == 0
            continue
        assert view["missing_sources"] == 1 and view["gap_counts"] == {"non_trade_source_conflict": 1}
        assert val(view, "known_subtotal") == 300 and view["net_pnl"]["value"] is None
        assert prior["net_pnl"]["value"] is None and prior["missing_lots"] == 1
        diagnostics = [r for r in result["detail"]["rows"] if r["fact_id"] == "earned"]
        assert len(diagnostics) == 2 and all(r["value"]["value"] is None for r in diagnostics)
        if alternative == "other":
            assert {r["opening_group"] for r in diagnostics} == {"unlinked"}
            assert {r["open_event_id"] for r in diagnostics} == {"new", "old"}
            assert view["by_opening"]["unlinked"]["missing_sources"] == 1
            assert current["missing_lots"] == current["sources"] == prior["sources"] == 1
            assert current["net_pnl"]["value"] is None and view["missing_lots"] == 2
            assert all(b["net_pnl"]["value"] is None for b in view["by_behavior"])
        else:
            assert "unlinked" not in view["by_opening"] and view["missing_lots"] == 1
            assert prior["sources"] == 2 and prior["missing_sources"] == 1
            assert val(current, "net_pnl") == 100
