"""Verified paired sellers belong to the same economic branches as standalone sellers."""
from dataclasses import replace
from decimal import Decimal
import json

import pytest

from domain.domain.combo_identity import build_combo_identity
from domain.domain.performance.evaluation_window import EvaluationWindow
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_evaluation_attribution_evidence import V1
from test_evaluation_branch_rates import mark, rates, read
from test_evaluation_inventory_proof import settlement
from test_evaluation_phase1 import DAY, END, SCOPE, START, option, report, val


def paired(writer, family="csp_lc", *, currency="USD", prefix="pair", count=1, start=1, seller=31,
           long_price=46, sign=True, fee="0", symbol=None):
    put_seller = family == "csp_lc"
    roles = ("funding_put", "participation_call") if put_seller else ("short_call", "long_put")
    group = "private-group-" + prefix
    symbol = symbol or ("0700.HK" if currency == "HKD" else "SYNTH")
    legs = []
    for index, (role, price) in enumerate(zip(roles, (seller, long_price))):
        kind = "put" if put_seller == (index == 0) else "call"
        # Preserve the same proceeds with different native contract multipliers.
        price = Decimal(price) / 5 if currency == "HKD" else price
        opening = option(prefix + "-" + kind, "open", start + index, symbol=symbol, currency=currency, contracts=count,
                         option_type=kind, strike=95 if kind == "put" else 100, price=price, fee=fee,
                         side="long" if index else "short", strategy="combo_yield")
        opening = replace(opening, multiplier=500 if currency == "HKD" else 100, raw_payload={**opening.raw_payload, "strategy_group_id": group, "leg_role": role})
        writer.upsert_trade_event(opening)
        legs.append(opening)
    if put_seller and sign:
        identity = {"group_id": group, "strategy": "combo_yield", "account": "lx", "symbol": legs[0].contract_key.underlying_symbol,
                    "original_contracts": count}
        for role, opened in zip(roles, legs):
            identity[role + "_open_event_id"] = opened.event_id
            identity[role + "_record_id"] = opened.lot_id
            identity[role + "_contract_key"] = opened.contract_key.to_dict()
        writer.insert_strategy_group_identity({**build_combo_identity(identity), "created_at_ms": legs[-1].event_time_ms})
    return legs


def exit_leg(writer, leg, *, price=1, day=8, fee="0", count=None, tag="", receipt=None, at=None):
    kind = "close" if receipt is None else "assignment" if leg.position_side == "short" else "exercise"
    price = Decimal(price) / 5 if leg.currency == "HKD" else price
    event = option(leg.event_id + "-x" + tag, kind, day, target=leg.lot_id, symbol=leg.contract_key.underlying_symbol,
                   option_type=leg.contract_key.option_type, strike=leg.contract_key.strike, currency=leg.currency,
                   contracts=count or leg.contracts, side=leg.position_side, price=price if not receipt else 0,
                   fee=fee, settlement=receipt)
    event = replace(event, event_time_ms=event.event_time_ms if at is None else at, multiplier=leg.multiplier)
    writer.upsert_trade_event(event)
    return event


@pytest.mark.parametrize(("family", "base", "extra"), [("csp_lc", "csp", "long_call"), ("cc_lp", "cc", "long_put")])
@pytest.mark.parametrize("currency", ["USD", "HKD"])
@pytest.mark.parametrize("positive", [True, False])
def test_seller_alone_votes_and_each_leg_reconciles(tmp_path, family, base, extra, currency, positive):
    writer = SQLiteOptionPositionsRepository(tmp_path / "verified.sqlite3")
    short, long = paired(writer, family, currency=currency, seller=31 if positive else 1, long_price=46 if positive else 1)
    exit_leg(writer, short, price=1 if positive else 31)
    exit_leg(writer, long, price=1 if positive else 46, day=12)
    sign = 1 if positive else -1
    with writer._connect() as conn:
        before = list(conn.iterdump())
    result = read(writer, V1)
    q = rates(result, (int(positive), 1), (int(positive), 1), "0.00")
    assert q["closed_n"] == 1 and q["open_n"] == q["pending_n"] == 0
    home, = result["homepage"]
    assert val(home["behavior"], "net_pnl") == val(home["earnings"], "net_pnl") == -1500 * sign
    assert home["behavior"]["verified_strategy_lots"] == 2
    group, = home["by_group"]
    assert {g["strategy"]: val(g, "net_pnl") for g in home["by_strategy"]} == {base: 3000 * sign, extra: -4500 * sign}
    assert group["strategy"] == family and val(group, "net_pnl") == -1500 * sign
    assert {part["leg"]: val(part, "net_pnl") for part in group["legs"]} == {base: 3000 * sign, extra: -4500 * sign}
    amounts = read(writer, V1, eval_strategy=family)["detail"]["rows"]
    assert {r["leg"]: val(r, "closed_cycle_pnl") for r in amounts} == {base: 3000 * sign, extra: -4500 * sign}
    vote, = read(writer, V1, eval_strategy=base)["detail"]["rows"]
    assert vote["completed_at_ms"] == START + 8 * DAY and vote["leg"] == base
    trades = report(writer, V1, eval_view="trade", eval_strategy=family, accounts=("lx",))["detail"]["rows"]
    assert len(trades) == 2 and {r["leg"] for r in trades} == {base, extra}
    assert sum(val(r, "value") for r in trades) == -1500 * sign
    assert {r["group_strategy"] for r in result["accounting"]["contributions"]["option_lots"]} == {family}
    with writer._connect() as conn:
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize("family", ["csp_lc", "cc_lp"])
@pytest.mark.parametrize("known", [False, True])
def test_open_long_does_not_delay_or_taint_the_seller(tmp_path, family, known):
    writer = SQLiteOptionPositionsRepository(tmp_path / "open-long.sqlite3")
    short, long = paired(writer, family, fee="1")
    exit_leg(writer, short, fee="2")
    result = read(writer, {**V1, "supplemental_valuation_marks": [mark(long, 1)] if known else []})
    q = rates(result, (1, 1), (1, 1), "0.00")
    assert not q["sample_only"] and not q["open_n"]
    rows = {r["status"]: r for r in result["detail"]["rows"]}
    assert val(rows["completed"], "closed_cycle_pnl") == 2997
    net = result["homepage"][0]["earnings"]
    if known:
        assert val(rows["open"], "current_cycle_pnl") == -4501
        assert val(net, "net_pnl") == -1504
    else:
        assert rows["open"]["current_cycle_pnl"]["value"] is None
        assert net["net_pnl"]["value"] is None and val(net, "verified_subtotal") == 2997


@pytest.mark.parametrize("family", ["csp_lc", "cc_lp"])
def test_open_seller_with_an_ordinary_exit_and_ineligible_long(tmp_path, family):
    writer = SQLiteOptionPositionsRepository(tmp_path / "mixed.sqlite3")
    short, long = paired(writer, family, seller=1, long_price=2)
    exit_leg(writer, long, price=10)
    writer.upsert_trade_event(option("ordinary", "open", 1, price=2))
    writer.upsert_trade_event(option("closed", "close", 4, price=1, target="ordinary"))
    gap = rates(read(writer, V1), (1, 1), (1, 1), "0.00")
    assert gap["open_pending_n"] == 1 and gap["sample_only"]
    result = read(writer, {**V1, "supplemental_valuation_marks": [mark(short, 2)]})
    q = rates(result, (1, 1), (1, 2), "-50.00")
    assert q["open_losses"] == 1 and not q["sample_only"]
    assert val(result["homepage"][0]["earnings"], "net_pnl") == 800


def test_paired_put_partial_assignment_keeps_stock_income_but_not_the_long(tmp_path):
    from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
    from domain.domain.performance.models import StockInstrumentKey
    from test_evaluation_inventory_proof import direct_sale

    writer = SQLiteOptionPositionsRepository(tmp_path / "receipt.sqlite3")
    short, long = paired(writer, count=2, seller=2, long_price=3)
    assigned = exit_leg(writer, short, receipt=settlement("buy"), count=1, tag="1")
    exit_leg(writer, short, count=1, tag="2", price="2.5", day=9)
    exit_leg(writer, long, day=10)
    batch = assigned_stock_lot_id_for_event(assigned.event_id)
    facts = {**V1, "supplemental_valuation_marks": [{**SCOPE, "fact_id": "book", "price_basis": "broker_book",
                "effective_at_ms": END, "instrument_key": StockInstrumentKey("SYNTH", "USD").instrument_key, "price": 94}],
             "corporate_actions_and_income": [
                 {**SCOPE, "kind": "coverage", "all_stock_lots": True, "status": "completeness_proven",
                  "covered_kinds": ["dividend"], "start_at_ms": START, "end_exclusive_at_ms": END},
                 {**SCOPE, "kind": "dividend_entitlement", "stock_lot_id": batch, "entitlement_id": "paid",
                  "net_amount_verified": True, "net_amount": "23", "at_ms": START + DAY * 10}]}
    for day, shares, gain in [(16, 40, 83), (18, 60, 23)]:
        writer.upsert_assigned_stock_event(direct_sale(day, target_stock_lot_id=batch, shares=shares,
                                                      price="93", stock_event_id="sale-" + str(day)))
        result = read(writer, facts)
        completed = day == 18
        rates(result, (1, 2) if completed else (0, 1), (1, 2), "0.00" if completed else "50.00")
        rows = result["detail"]["rows"]
        held, = [r for r in rows if r["stock_lot_ids"]]
        assert held["status"] == ("completed" if completed else "open")
        assert val(held, "current_cycle_pnl") == gain
        group, = result["homepage"][0]["by_group"]
        assert val(group, "net_pnl") == gain - 50 - 400
        assert {r["leg"]: val(r, "net_pnl") for r in group["legs"]} == {"csp": gain - 50, "long_call": -400}
    facts["corporate_actions_and_income"].pop(0)
    assert rates(read(writer, facts), (0, 1), (0, 1), "0.00")["pending_n"] == 1


@pytest.mark.parametrize("paired_first", [True, False])
def test_one_vote_across_ordinary_and_paired_rolls(tmp_path, paired_first):
    writer = SQLiteOptionPositionsRepository(tmp_path / "roll.sqlite3")
    seller, extra = paired(writer, start=-3 if paired_first else 2, seller=2 if paired_first else 1, long_price=2)
    ordinary = option("ordinary", "open", 2 if paired_first else -3, price=1 if paired_first else 2, strike=90)
    writer.upsert_trade_event(ordinary)
    first, last = (seller, ordinary) if paired_first else (ordinary, seller)
    closing = exit_leg(writer, first, price=1, day=-1)
    exit_leg(writer, last, price="1.5", day=4)
    exit_leg(writer, extra, price=5, day=6)
    link = {"fact_id": "roll", "evidence_refs": ["proof"], "close_event_id": closing.event_id,
            "open_event_id": last.event_id}
    facts = {**V1, "roll_step_links": [link, link]}
    if paired_first:
        facts["supplemental_valuation_marks"] = [mark(extra, 3, START)]
    result = read(writer, facts, eval_strategy="csp")
    rates(result, (1, 1), (1, 1), "0.00")
    seller_cycle, = result["detail"]["rows"]
    assert val(seller_cycle, "closed_cycle_pnl") == 50
    assert seller_cycle["source_open_event_id"] == first.event_id
    assert val(result["homepage"][0]["earnings"], "net_pnl") == (150 if paired_first else 250)
    assert len(read(writer, facts, eval_strategy="csp_lc")["detail"]["rows"]) == 2


@pytest.mark.parametrize("reason", ["missing", "void", "overlap"])
def test_unproven_pair_leaves_both_independent_seller_votes(tmp_path, reason):
    from test_evaluation_behavior import void

    writer = SQLiteOptionPositionsRepository(tmp_path / "conflict.sqlite3")
    short, long = paired(writer, sign=reason != "missing")
    exit_leg(writer, short)
    if reason == "void":
        writer.upsert_trade_event(replace(void(long), lot_id=None))
    if reason == "overlap":
        claim = writer.get_strategy_group_identity("private-group-pair")
        writer.insert_strategy_group_identity({**build_combo_identity({**claim, "group_id": "second"}),
                                               "created_at_ms": START + 3 * DAY})
    writer.upsert_trade_event(option("independent", "open", 1, price=1, symbol="ELSE"))
    writer.upsert_trade_event(option("loss", "close", 3, price=2, symbol="ELSE", target="independent"))
    result = read(writer, V1)
    q = rates(result, (1, 2), (1, 2), "0.00")
    home, = result["homepage"]
    assert not q["pending_attribution_lots"] and not q["open_n"]
    assert not home["by_group"] and home["behavior"]["disputed_pair_lots"]
    assert val(home["earnings"], "verified_subtotal") == 3000 - 100


def test_assigned_cc_waits_for_its_delivery_ignores_put_hedge_and_leaves_stock_with_put(tmp_path):
    from domain.domain.assigned_stock import assigned_stock_lot_id_for_event

    writer = SQLiteOptionPositionsRepository(tmp_path / "covered.sqlite3")
    writer.upsert_trade_event(option("origin", "open", -7, price=1))
    writer.upsert_trade_event(option("recv", "assignment", -6, target="origin", settlement=settlement("buy")))
    short, long = paired(writer, "cc_lp", start=-5, seller=2, long_price=5)
    batch = assigned_stock_lot_id_for_event("recv")
    exit_leg(writer, short, day=-2, receipt={**settlement("sell", 100, batch), "event_time_ms": START + 2 * DAY})
    facts = {**V1, "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True,
             "status": "completeness_proven", "covered_kinds": ["dividend"], "start_at_ms": START - 10 * DAY,
             "end_exclusive_at_ms": END + DAY}]}
    result = read(writer, facts)
    rates(result, (2, 2), (2, 2), "0.00")
    by_strategy = {r["strategy"]: r for r in result["detail"]["rows"] if r["status"] == "completed"}
    assert val(by_strategy["cc"], "closed_cycle_pnl") == 200
    assert val(by_strategy["csp"], "closed_cycle_pnl") == 600
    assert by_strategy["cc"]["completed_at_ms"] == START + 2 * DAY
    before = read(writer, facts, period=EvaluationWindow("statement", START - DAY * 10, START))
    rates(before, (0, 0), (0, 0), None)
    assert not [r for r in before["detail"]["rows"] if r["status"] == "completed"]


def test_paired_order_splits_do_not_create_extra_seller_votes(tmp_path):
    from test_evaluation_branch_rates import fill

    writer = SQLiteOptionPositionsRepository(tmp_path / "parts.sqlite3")
    seller, long = paired(writer, count=2, seller=2, long_price=3)
    for i, price in enumerate((1, "2.5")):
        end = option("part-" + str(i), "close", 5, price=price, target=seller.lot_id)
        writer.upsert_trade_event(fill(end, "private-close"))
    exit_leg(writer, long)
    result = read(writer, V1, eval_strategy="csp")
    rates(result, (1, 1), (1, 1), "0.00")
    row, = result["detail"]["rows"]
    assert val(row, "closed_cycle_pnl") == 50 and row["contracts"] == len(row["allocation_ids"]) == 2


@pytest.mark.parametrize("family", ["csp_lc", "cc_lp"])
@pytest.mark.parametrize("part", ["seller", "hedge"])
@pytest.mark.parametrize("proof", ["valid", "short", "missing"])
def test_verified_deferred_receipt_preserves_other_seller_votes_only(tmp_path, family, part, proof):
    from domain.domain.assigned_stock import assigned_stock_lot_id_for_event

    writer = SQLiteOptionPositionsRepository(tmp_path / "timing.sqlite3")
    hedge = part == "hedge"
    short, long = paired(writer, family, count=1 if hedge else 2, seller=2, long_price=1)
    first = exit_leg(writer, short, price=1 if hedge else 3, day=3, count=1, tag="first")
    leg = long if hedge else short
    buy = family == "csp_lc"
    if buy:
        receipt = settlement("buy")
    else:
        writer.upsert_trade_event(option("source", "open", -4, price=1))
        writer.upsert_trade_event(option("recv", "assignment", -3, target="source", settlement=settlement("buy")))
        receipt = settlement("sell", target=assigned_stock_lot_id_for_event("recv"))
    cut = START + 7 * DAY
    receipt.update(event_time_ms=cut, price=str(leg.contract_key.strike))
    if proof == "short":
        receipt["shares"] = 99
    if proof == "missing":
        receipt.pop("shares")
    delayed = exit_leg(writer, leg, count=1, day=5, receipt=receipt, fee="1" if hedge else "0")
    base = "csp" if family == "csp_lc" else "cc"
    for day, boundary in [(4, "statement"), (6, "statement"), (7, "statement"), (7, "observation"), (9, "statement")]:
        window = EvaluationWindow(boundary, START, START + day * DAY)
        result = read(writer, V1, period=window, eval_strategy=base)
        quality = result["homepage"][0]["trade_quality"]
        completed = [r for r in result["detail"]["rows"] if r["terminal_event_id"] == first.event_id]
        vote, = completed
        assert vote["status"] == "completed" and vote["completed_at_ms"] == START + 3 * DAY
        assert val(vote, "closed_cycle_pnl") == (100 if hedge else -100)
        if proof != "valid" and day >= 5:
            assert not result["homepage"][0]["by_group"]
            # The pre-existing Put stock may have an unverified sale. Only
            # the delayed allocation can suspend this group's seller.
            seller, = [r for r in quality["cycles"] if r["strategy"] == base]
            assert quality["closed_n"] == 1 and seller["pending_n"] == int(not hedge)
            continue
        unsettled = 5 <= day < 7 or (day == 7 and boundary == "statement")
        if unsettled:
            assert not [s for s in result["accounting"]["contributions"]["assigned_stock"]["lots"]
                        if s["source_assignment_event_id"] == delayed.event_id]
            assert quality["pending_n"] == int(not hedge)
            assert quality["completed_win_rate"]["numerator"] == int(hedge)
            assert quality["closed_n"] == 1
            pair_lots = [o for o in result["accounting"]["contributions"]["option_lots"]
                         if o["open_event_id"] in {short.event_id, long.event_id}]
            assert {o["intent"]["attribution"] for o in pair_lots} == {"pending"}
            assert {o["attribution"] for o in pair_lots} == {"verified"}
        if day >= 7 and not unsettled and not hedge:
            other, = [r for r in result["detail"]["rows"] if r["terminal_event_id"] == delayed.event_id]
            assert other["status"] == ("open" if buy else "completed")
            assert other["completed_at_ms"] == (None if buy else cut)
    if hedge and proof == "valid":
        for left in (START, cut):
            actual = read(writer, V1, EvaluationWindow("statement", left, START + 9 * DAY), eval_strategy=family)
            record, = [r for r in actual["detail"]["rows"] if r["terminal_event_id"] == delayed.event_id]
            assert record["completed_at_ms"] == cut and val(record, "closed_cycle_pnl") == -101
            # The independent seller finished before this window.
            if left == cut:
                assert not [r for r in actual["detail"]["rows"] if r["terminal_event_id"] == first.event_id]


@pytest.mark.parametrize("market", ["hk", "us"])
def test_paired_rates_and_leg_amounts_through_local_and_signed_loopback(tmp_path, monkeypatch, market):
    from test_evaluation_rate_dispatch import (bound, call_bot, cli, control, parse_args, positions, query_http,
                                               query_option_performance, TOKEN, YTD, _running)
    writer, config, evidence = bound(tmp_path, monkeypatch, market=market, mixed=True, capital=False)
    for family, ccy in (("cc_lp", "HKD"), ("csp_lc", "USD")):
        short, long = paired(writer, family, currency=ccy, prefix=ccy)
        exit_leg(writer, short)
        exit_leg(writer, long)
    with writer._connect() as db:
        before = list(db.iterdump())
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    args = ["option-performance", "report", "--config-key", market, "--basis", "evaluation", "--account", "lx",
            "--as-of-date", YTD["as_of_date"]]
    original = cli.handle_option_performance_command(parse_args([*args, "--evidence-file", str(evidence)]))
    request = {**YTD, "config_key": market, "account": "lx"}
    for h in original["homepage"]:
        if h["currency"] == "HKD":
            rates({"homepage": [h]}, (1, 1), (1, 1), "0.00")
            assert val(h["earnings"], "net_pnl") == -1500
        else:
            rates({"homepage": [h]}, (2, 2), (3, 3), "0.00")
            assert val(h["earnings"], "net_pnl") == 154 - 1500

    def check():
        req = dict(request)
        for currency in ("HKD", "USD"):
            raw, model = call_bot(req)
            assert raw["quality"]["input_digest"] == original["quality"]["input_digest"]
            assert raw["homepage"] == model["homepage"] == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(req)[0]["homepage"]
            home, = raw["homepage"]
            assert home["currency"] == currency and home["trade_quality"]["completed_win_rate"]["numerator"] == (
                1 if currency == "HKD" else 2)
            assert len(json.dumps(model, ensure_ascii=False).encode()) <= 6000
            assert "private-group-" not in json.dumps(model)
            assert bool(raw["next_cursor"]) == (currency == "HKD")
            req["cursor"] = raw["next_cursor"]
        screen = control(market)
        assert all(t in screen for t in ("Long Put", "Long Call", "-1,500", "+3,000", "-4,500",
                                          "已完成交易胜率 100.00%（2/2）", "当前盈利交易占比 100.00%（3/3）"))
        assert "private-group-" not in screen
        assert "已终结期权净收益" in control(market, "/income lx")
    check()
    server = query_http.create_performance_query_server(config_key=market, config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "unread"))
        assert query_option_performance(request, url=url, token=TOKEN)[0] == original
        assert cli.handle_option_performance_command(parse_args(args)) == original
        check()
    with writer._connect() as db:
        assert list(db.iterdump()) == before


def test_two_hedges_on_a_dense_signed_page_keep_every_seller_and_amount(tmp_path, monkeypatch):
    from test_evaluation_branch_rates import linked_income
    from test_evaluation_cutoff import control_screen, TICK
    from test_evaluation_rate_dispatch import _dense_ledger, call_bot, positions

    _, evidence, clock = _dense_ledger(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    facts = json.loads(evidence.read_text())
    facts["corporate_actions_and_income"].append(linked_income("open-put", 43, 10, currency="HKD",
                                                              attribution_verified=False))
    evidence.write_text(json.dumps(facts))
    for family in ("csp_lc", "cc_lp"):
        short, long = paired(writer, family, currency="HKD", prefix=family, symbol="00702.HK")
        exit_leg(writer, short)
        if family == "csp_lc":
            exit_leg(writer, long)
    payload = {"basis": "evaluation", "config_key": "hk", "account": "lx", "broker": "futu"}
    first, visible = call_bot(payload)
    assert first["homepage"] == visible["homepage"] == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0]["homepage"]
    hk, = first["homepage"]
    rates(first, (4, 5), (4, 5), "0.00")
    legs = {leg["leg"]: leg for item in hk["by_group"] for leg in item.get("legs", [])}
    assert val(legs["csp"], "net_pnl") == val(legs["cc"], "net_pnl") == 3000
    assert val(legs["long_call"], "net_pnl") == -4500 and legs["long_put"]["verified_subtotal"]["value"] is None
    assert hk["trade_quality"]["pending_n"] == 1 and hk["trade_quality"]["open_pending_n"] == 3
    screen = control_screen("hk").response_text
    assert all(t in screen for t in ("Long Call -4,500", "Long Put 缺证", "已完成交易胜率 80.00%（4/5）", "未平仓影响待核"))
    clock.tick += 5000
    second, model = call_bot({**payload, "cursor": first["next_cursor"]})
    for page in (first, visible, second, model):
        assert len(json.dumps(page, ensure_ascii=False).encode()) <= 6000
        assert page["period"] == first["period"] and page["period"]["valuation_end_at_ms"] == TICK
    assert second["homepage"][0]["currency"] == "USD" and not second["next_cursor"]


@pytest.mark.parametrize("family", ["cc_lp", "ordinary"])
@pytest.mark.parametrize("basis", ["actual", "missing", "estimated"])
def test_cc_counts_on_delivery_when_only_the_sold_stock_fee_is_missing(tmp_path, family, basis):
    from domain.domain.assigned_stock import assigned_stock_lot_id_for_event

    writer = SQLiteOptionPositionsRepository(tmp_path / "sale.sqlite3")
    writer.upsert_trade_event(option("origin", "open", 1, price=1))
    writer.upsert_trade_event(option("recv", "assignment", 2, target="origin", settlement=settlement("buy")))
    if family == "ordinary":
        short = option("call", "open", 3, price=2, option_type="call", strike=100)
        writer.upsert_trade_event(short)
    else:
        short, long = paired(writer, family, start=3, seller=2, long_price=2)
        exit_leg(writer, long, price=1, day=5)
    cut = START + 7 * DAY
    sale = settlement("sell", target=assigned_stock_lot_id_for_event("recv"))
    sale.update(event_time_ms=cut, fee_provenance={"basis": basis, "source": "synthetic", "reason": "receipt"})
    if basis != "missing":
        sale["fee_provenance"]["amount"] = "3"
    if basis == "actual":
        sale["fees"] = "3"
    else:
        sale.pop("fees")
    exit_leg(writer, short, day=6, fee="1", receipt=sale)
    facts = {**V1, "corporate_actions_and_income": [{**SCOPE, "kind": "coverage", "all_stock_lots": True,
             "status": "completeness_proven", "covered_kinds": ["dividend"], "start_at_ms": START, "end_exclusive_at_ms": END}]}
    before = read(writer, facts, EvaluationWindow("statement", START, cut), eval_strategy="cc")
    assert before["detail"]["rows"][0]["status"] == "pending"
    for window in (EvaluationWindow("observation", START, cut), EvaluationWindow("statement", START, END)):
        result = read(writer, facts, window, eval_strategy="cc")
        wins = 2 if basis == "actual" else 1
        q = rates(result, (wins, wins), (wins, wins), "0.00")
        assert q["pending_n"] == 2 - wins and not q.get("holding_pending_n")
        row, = result["detail"]["rows"]
        assert row["completed_at_ms"] == cut and val(row, "closed_cycle_pnl") == 199
        home, = result["homepage"]
        assert val(next(g for g in home["by_strategy"] if g["strategy"] == "cc"), "net_pnl") == 199
        selected = home["by_group"] if family == "cc_lp" else home["by_strategy"]
        group = next(g for g in selected if g["strategy"] in ("cc_lp", "cc"))
        assert val(group, "net_pnl") == (99 if family == "cc_lp" else 199)
        if basis == "actual":
            assert val(home["earnings"], "net_pnl") == 597 + val(group, "net_pnl")
        else:
            assert "actual_stock_sale_fee_missing" in home["earnings"]["net_pnl"]["missing_reasons"]
            assert home["earnings"]["net_pnl"]["value"] is None


@pytest.mark.parametrize(("family", "base", "option_type", "extra"), [
    ("csp_lc", "csp", "put", "long_call"), ("cc_lp", "cc", "call", "long_put")])
def test_unallocated_roll_keeps_destination_role_without_a_vote(tmp_path, family, base, option_type, extra):
    from test_evaluation_branch_rates import link

    writer = SQLiteOptionPositionsRepository(tmp_path / "changed-size.sqlite3")
    old = option("old", "open", 1, price=2, option_type=option_type, strike=90 if base == "csp" else 110)
    writer.upsert_trade_event(old)
    prior = exit_leg(writer, old, price=1, day=4)
    short, long = paired(writer, family, count=2, start=5, seller=2, long_price=2)
    exit_leg(writer, short, price="2.5", day=9)
    exit_leg(writer, long, day=10)
    facts = {**V1, "roll_step_links": [link(prior.event_id, short.event_id)]}
    result = read(writer, facts, eval_strategy=family)
    assert rates(result, (0, 0), (0, 0), None)["pending_n"] == 1
    rows = {row["leg"]: row for row in result["detail"]["rows"]}
    assert rows[extra]["status"] == "completed"
    seller, = read(writer, facts, eval_strategy=base)["detail"]["rows"]
    assert rows[base] == seller and seller["status"] == "pending"
    assert seller["source_open_event_id"] == short.event_id
    assert seller["current_cycle_pnl"]["value"] is None and seller["contracts"] == 2


@pytest.mark.parametrize("fee", [True, False])
def test_partial_pair_strategy_detail_reaches_last_currency_and_last_row(tmp_path, monkeypatch, fee):
    from test_evaluation_cutoff import setup_dispatch, TICK
    from test_evaluation_rate_dispatch import (call_bot, cli, parse_args, positions, query_http, TOKEN, _running)

    writer, config, evidence, clock = setup_dispatch(tmp_path, monkeypatch, "us")
    short, _ = paired(writer, "csp_lc", symbol="PAIR", count=2, seller=3, long_price=4)
    receipt = settlement("buy")
    if not fee:
        receipt.pop("fees")
        receipt["fee_provenance"] = {"basis": "missing", "source": "synthetic", "reason": "not posted"}
    exit_leg(writer, short, day=7, count=1, receipt=receipt)
    args = ["option-performance", "report", "--config-key", "us", "--basis", "evaluation",
            "--account", "lx", "--eval-view", "strategy"]
    original = cli.handle_option_performance_command(parse_args([*args, "--evidence-file", str(evidence)]))
    rows = original["detail"]["rows"]
    assert len(rows) == 8
    assert {row["leg"] for row in original["homepage"][-1]["by_group"][0]["legs"]} == {"csp", "long_call"}
    seller = next(row for row in rows if row["currency"] == "USD" and row["strategy"] == "csp")
    assert ("actual_stock_settlement_fee_missing" in seller["earnings"]["net_pnl"]["missing_reasons"]) == (not fee)

    def check():
        payload = {"basis": "evaluation", "config_key": "us", "account": "lx", "eval_view": "strategy"}
        collected = []
        for _ in range(len(rows)):
            raw, model = call_bot(payload)
            assert raw["rows"] == model["rows"] == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0]["rows"]
            assert raw["period"]["valuation_end_at_ms"] == TICK
            assert raw["quality"]["input_digest"] == original["quality"]["input_digest"]
            assert max(len(json.dumps(item, ensure_ascii=False).encode()) for item in (raw, model)) <= 6000
            collected.extend(raw["rows"])
            if not raw["next_cursor"]:
                break
            payload["cursor"] = raw["next_cursor"]
        assert [(r["currency"], r["strategy"]) for r in collected] == [(r["currency"], r["strategy"]) for r in rows]
        assert [(r["lots"], r["contracts"]) for r in collected] == [(r["lots"], r["contracts"]) for r in rows]

    check()
    server = query_http.create_performance_query_server(config_key="us", config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "unused"))
        assert cli.handle_option_performance_command(parse_args(args)) == original
        check()
