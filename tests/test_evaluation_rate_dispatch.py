"""One currency and both rates per signed page, through real local and loopback consumers."""
from decimal import Decimal
import json

import pytest

from src.application.agent_tools import positions
from src.application.agent_tool_contracts import AgentToolError
from src.application.bot.control.command_parser import parse_bot_control_command
from src.application.bot.control.contracts import BotInboundRequest, ControlCommand
from src.application.bot.control.inbound_control import execute_explicit_control
from src.application.performance import query_http
from src.infrastructure.option_performance_client import query_option_performance
from src.interfaces.cli import option_performance as cli
from src.interfaces.cli.main import parse_args
from test_evaluation_branch_rates import fill, linked_income, population, rates
from test_evaluation_dispatch import TOOL, YTD, bound, call_bot
from test_evaluation_phase1 import END, option, val
from test_performance_query_service import TOKEN, _running


def control(market, command="/income lx 评价", **params):
    request = BotInboundRequest(text=command, sender_id="synthetic", config_key=market)
    args = {**parse_bot_control_command(command).arguments, "as_of_date": YTD["as_of_date"], **params}
    response = execute_explicit_control(ControlCommand(TOOL, args), request=request, command_id="branches", operation_store=None)
    assert response.ok
    return response.response_text


def two_markets(tmp_path, monkeypatch, market):
    writer, config, evidence = bound(tmp_path, monkeypatch, market=market, mixed=True, capital=False)
    facts = json.loads(evidence.read_text())
    for row in facts["supplemental_valuation_marks"]:
        if row["effective_at_ms"] == END:
            row["price"] = 92  # existing +57 closed call, 197 − 300 open Put
    facts["supplemental_valuation_marks"] += population(writer, [1]*5 + [-1], [-1, -1])
    facts["supplemental_valuation_marks"] += population(writer, [1, 0, -1], [1]*3, "HKD")
    # No account totals are used to assess the branches.
    facts.pop("account_equity_observations")
    evidence.write_text(json.dumps(facts))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    return writer, config, evidence


def assert_screen(text):
    assert "估值端点 2026-01-31 00:00:00.000 北京时间 · 事件前" in text
    hk, usd = text.split("USD · 本期整体表现")
    assert all(t in hk for t in ("HKD", "已完成交易胜率 33.33%（1/3）", "当前盈利交易占比 66.67%（4/6）",
                                  "未平仓影响 +33.33 个百分点", "未平仓 · 盈利 3 · 亏损 0 · 打平 0 · 待核 0"))
    assert all(t in usd for t in ("已完成交易胜率 85.71%（6/7）", "当前盈利交易占比 60.00%（6/10）",
                                   "未平仓影响 -25.71 个百分点", "未平仓 · 盈利 0 · 亏损 3 · 打平 0 · 待核 0"))
    assert text.count("已完成交易胜率") == text.count("当前盈利交易占比") == 2


@pytest.mark.parametrize("market", ["us", "hk"])
def test_same_currency_page_and_signed_rates_local_and_http(tmp_path, monkeypatch, market):
    writer, config, evidence = two_markets(tmp_path, monkeypatch, market)
    payload = {**YTD, "config_key": market, "account": "lx"}
    args = ["option-performance", "report", "--config-key", market, "--basis", "evaluation",
            "--account", "lx", "--as-of-date", payload["as_of_date"]]
    with writer._connect() as conn:
        before = list(conn.iterdump())
    original = cli.handle_option_performance_command(parse_args([*args, "--evidence-file", str(evidence)]))
    expected = {"USD": ((6, 7), (6, 10), "-25.71"), "HKD": ((1, 3), (4, 6), "33.33")}
    for home in original["homepage"]:
        rates({"homepage": [home]}, *expected[home["currency"]])
    assert len(original["homepage"]) == 2

    def check():
        seen = []
        request = dict(payload)
        while True:
            agent = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)[0]
            raw, model = call_bot(request)
            assert raw["quality"]["input_digest"] == original["quality"]["input_digest"]
            assert raw["homepage"] == model["homepage"] == agent["homepage"]
            for page in (raw, model, agent):
                assert len(json.dumps(page, ensure_ascii=False).encode()) <= 6000
            home, = raw["homepage"]
            seen.append(home["currency"])
            assert len(seen) <= 2
            first, second, delta = expected[home["currency"]]
            q = home["trade_quality"]
            for k, (wins, count) in (("completed_win_rate", first), ("current_profit_share", second)):
                assert (q[k]["numerator"], q[k]["denominator"]) == (wins, count)
                assert abs(val(q, k) - Decimal(wins)/count) < Decimal(".000000001")
            assert format(val(q, "open_impact_pp"), ".2f") == delta
            if not model["next_cursor"]:
                break
            request["cursor"] = model["next_cursor"]
        assert seen == ["HKD", "USD"]
        assert_screen(control(market))
        return request

    follow = check()
    server = query_http.create_performance_query_server(config_key=market, config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "never-used"))
        assert query_option_performance(payload, url=url, token=TOKEN)[0] == original
        assert cli.handle_option_performance_command(parse_args(args)) == original
        check()
    with writer._connect() as conn:
        assert list(conn.iterdump()) == before
    monkeypatch.delenv("OM_PERFORMANCE_SERVICE_URL")
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    facts = json.loads(evidence.read_text())
    facts["supplemental_valuation_marks"].pop()
    evidence.write_text(json.dumps(facts))
    with pytest.raises(AgentToolError, match="cursor"):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call(follow)


def test_no_open_proof_cannot_say_zero_effect_and_no_denominator_is_unavailable(tmp_path, monkeypatch):
    writer, _, evidence = bound(tmp_path, monkeypatch, mixed=True, extra=True)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    facts = json.loads(evidence.read_text())
    facts["supplemental_valuation_marks"].clear()
    evidence.write_text(json.dumps(facts))
    screen = control("us")
    assert "仅可核样本" in screen and "原凭证 2 批" in screen
    assert "已完成交易胜率 100.00%（2/2）" in screen and "当前盈利交易占比 100.00%（2/2）" in screen
    assert "未平仓影响待核（可核样本差 +0.00 个百分点）" in screen and "未平仓影响 +0.00" not in screen
    assert "未平仓 · 盈利 0 · 亏损 0 · 打平 0 · 待核 1" in screen
    early = control("us", as_of_date="2026-01-15")
    assert "已完成交易胜率 不可算（0/0）" in early and "当前盈利交易占比 不可算（0/0）" in early
    assert "可核样本差 不可算" in early and "0.00%" not in early


def test_many_partial_fills_are_one_branch_across_typed_pages(tmp_path, monkeypatch):
    writer, _, evidence = bound(tmp_path, monkeypatch, mixed=True)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    writer.upsert_trade_event(option("batch", "open", 1, symbol="MULTI", price=2, contracts=120))
    for i in range(120):
        writer.upsert_trade_event(fill(option("part-" + str(i), "close", 3, symbol="MULTI", target="batch",
                                             price="1"), "private-exit"))
    request = {**YTD, "account": "lx", "eval_view": "cycle", "eval_symbol": "MULTI"}
    seen, amounts, screens = [], [], []
    first_sample_id = None
    for page_idx in range(12):
        data, model = call_bot(request)
        params = {k: v for k, v in request.items() if k in ("eval_symbol", "cursor")}
        screens.append(control("us", command="/income lx 评价 周期", **params))
        part = model["row_page"]
        assert f"allocation_ids {part['offset'] + 1}–{part['end_exclusive']}/120" in screens[-1]
        assert "private-" not in json.dumps([data, model])
        assert model["detail"]["count"] == 1 and model["row_page"]["field"] == "allocation_ids"
        row, = model["rows"]
        assert row["open_event_id"] == "batch"
        assert row["sample_id"]
        if page_idx == 0:
            first_sample_id = row["sample_id"]
        else:
            assert row["sample_id"] == first_sample_id
            assert "closed_cycle_pnl" not in row and "current_cycle_pnl" not in row
        seen.extend(row["allocation_ids"])
        if "closed_cycle_pnl" in row:
            amounts.append(val(row, "closed_cycle_pnl"))
        assert len(json.dumps(model, ensure_ascii=False).encode()) <= 6000
        if not model.get("next_cursor"):
            break
        request["cursor"] = model["next_cursor"]
    assert len(seen) == len(set(seen)) == 120 and amounts == [12000]
    assert "completed +12,000" in screens[0] and all("12,000" not in s for s in screens[1:])
    whole = call_bot({**YTD, "account": "lx"})[0]
    assert whole["homepage"][0]["trade_quality"]["closed_n"] == 2


def _dense_ledger(tmp_path, monkeypatch):
    from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
    from test_evaluation_cutoff import setup_dispatch, TICK
    from test_evaluation_inventory_proof import direct_sale, settlement
    from test_evaluation_phase1 import DAY, START
    from test_evaluation_strategy_sharpe import daily_facts

    writer, config, evidence, clock = setup_dispatch(tmp_path, monkeypatch, "hk")
    h = {"symbol": "00888", "currency": "HKD"}
    writer.upsert_trade_event(option("carry", "open", -4, price=4, **h))
    writer.upsert_trade_event(option("assignment-hk", "assignment", 5, target="carry",
                                     settlement={**settlement("buy"), "currency": "HKD"}, **h))
    writer.upsert_assigned_stock_event(direct_sale(target_stock_lot_id=assigned_stock_lot_id_for_event("assignment-hk"),
        currency="HKD", symbol="00888", shares=50, fees="0", fee_provenance={
            "basis": "estimated", "source": "synthetic", "reason": "unknown", "amount": "2.404169"}))
    for kind in ("put", "call"):
        writer.upsert_trade_event(option("open-" + kind, "open", 6, option_type=kind, price=4, **h))
        writer.upsert_trade_event(option("close-" + kind, "close", 27, option_type=kind, price=1,
                                         target="open-" + kind, fee=".231145", **h))
    writer.upsert_trade_event(option("manual", "open", 8, price="2.25", strategy=None, **h))
    writer.upsert_trade_event(option("manual-x", "close", 9, price="1.95", target="manual", **h))
    writer.upsert_trade_event(option("carried", "open", -3, price=6, option_type="call", strike="105", **h))
    writer.upsert_trade_event(option("carried-x", "close", 15, price="8.62", option_type="call", strike="105",
                                     target="carried", **h))
    for kind in ("put", "call"):
        target = "HKDlong" + kind
        writer.upsert_trade_event(option(target + "-exit", "close", 11, price="1.532146", side="long",
                                         symbol="00700", option_type=kind, currency="HKD", target=target))
    facts = json.loads(evidence.read_text())
    series, rates = daily_facts([START - 1] + [START + i * DAY for i in range(1, 29)] + [TICK], currency="HKD")
    series["balance_boundary"] = "after_events"
    for item in series["observations"][:5] + rates[:5]:
        item.pop("evidence_refs")
    facts.update(strategy_daily_returns=[series], risk_free_rate_series=rates)
    evidence.write_text(json.dumps(facts))
    return config, evidence, clock


def test_dense_automatic_cutoff_keeps_both_rates_gaps_and_signed_continuation(tmp_path, monkeypatch):
    from test_evaluation_cutoff import control_screen, TICK

    _, _, clock = _dense_ledger(tmp_path, monkeypatch)
    request = {"basis": "evaluation", "account": "lx", "config_key": "hk", "broker": "futu"}
    first, model = call_bot(request)
    assert first["next_cursor"] and model["next_cursor"] == first["next_cursor"]
    assert first["period"]["valuation_end_at_ms"] == TICK
    home, = first["homepage"]
    assert home["currency"] == "HKD" and home["risk"]["sharpe"]["missing_interval_count"] == 5
    assert first["detail"]["gap_query"] == {"eval_view": "gaps"}
    assert home["behavior"]["estimated_stock_sale_fees"]["value"] == "2.404169"
    assert home["behavior"]["by_opening"]["carry_in"]["lots"] == 2
    assert len(home["behavior"]["by_behavior"]) == 4
    assert home["earnings"]["pending_amount"]["value"] is None
    assert home["behavior"]["classified_lots"] > home["behavior"]["documented_lots"]
    quality = home["trade_quality"]
    for key in ("completed_win_rate", "current_profit_share"):
        assert (quality[key]["numerator"], quality[key]["denominator"]) == (3, 4)
    assert quality["open_pending_n"] == 3 and quality["sample_only"]
    screen = control_screen("hk").response_text
    assert "未平仓影响待核" in screen and screen.count("75.00%（3/4）") == 2
    clock.tick += 5000
    second, visible = call_bot({**request, "cursor": first["next_cursor"]})
    assert not second["next_cursor"] and second["homepage"][0]["currency"] == "USD"
    for page in (first, model, second, visible):
        assert len(json.dumps(page, ensure_ascii=False).encode()) <= 6000
        assert page["period"] == first["period"] and page["quality"] == first["quality"]


@pytest.mark.parametrize("with_cash", [False, True])
def test_dense_page_keeps_unlinked_income_and_rates_on_local_and_remote_tools(tmp_path, monkeypatch, with_cash):
    from test_evaluation_collateral import cash, when
    from test_evaluation_cutoff import NOW, TICK, control_screen

    config, evidence, clock = _dense_ledger(tmp_path, monkeypatch)
    facts = json.loads(evidence.read_text())
    if with_cash:
        facts["custody_observations"].append(cash(6, 1000, 1000, currency="HKD"))
    facts["corporate_actions_and_income"].append(linked_income("open-put", 43, 10, currency="HKD",
                                                              attribution_verified=False))
    evidence.write_text(json.dumps(facts))
    request = {"basis": "evaluation", "account": "lx", "config_key": "hk"}
    args = ["option-performance", "report", "--config-key", "hk", "--basis", "evaluation", "--account", "lx"]
    local = cli.handle_option_performance_command(parse_args([*args, "--evidence-file", str(evidence)]))
    hk = local["homepage"][0]
    assert hk["currency"] == "HKD" and len(hk["behavior"]["by_behavior"]) == 5
    rates({"homepage": [hk]}, (2, 3), (2, 3), "0.00")

    def check():
        clock.tick = NOW
        page, model = call_bot(request)
        assert page == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)[0]
        assert page["next_cursor"] and page["period"]["valuation_end_at_ms"] == TICK
        home, = page["homepage"]
        q = home["trade_quality"]
        assert q["open_pending_n"] == 3 and q["pending_n"] == 1
        for field in ("completed_win_rate", "current_profit_share"):
            assert (q[field]["numerator"], q[field]["denominator"]) == (2, 3)
        view = home["behavior"]
        assert val(view, "known_subtotal") == val(hk["behavior"], "known_subtotal")
        assert view["by_opening"]["unlinked"]["missing_sources"] == 1
        assert {v["behavior"] for v in view["by_behavior"]} >= {"sell_put", "sell_call", "buy_call", "buy_put"}
        assert home["risk"]["sharpe"]["missing_interval_count"] == 5
        assert val(view, "estimated_stock_sale_fees") == Decimal("2.404169")
        if with_cash:
            assert home["risk"]["collateral"]["first_observed_at_ms"] == when(6)
        assert {r["strategy"] for r in home["by_strategy"]} >= {"csp", "cc"}
        screen = control_screen("hk").response_text
        assert "无法挂接 · 1 条" in screen and "未平仓影响待核" in screen
        assert screen.count("已完成交易胜率") == screen.count("当前盈利交易占比") == 2
        assert "已完成交易胜率 66.67%（2/3）" in screen and "当前盈利交易占比 66.67%（2/3）" in screen
        clock.tick += 5000
        second, visible = call_bot({**request, "cursor": model["next_cursor"]})
        assert second["homepage"][0]["currency"] == "USD" and not second["next_cursor"]
        for part in (page, model, second, visible):
            assert len(json.dumps(part, ensure_ascii=False).encode()) <= 6000
            assert part["period"] == local["period"] and part["quality"]["input_digest"] == local["quality"]["input_digest"]

    check()
    server = query_http.create_performance_query_server(config_key="hk", config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "unused"))
        clock.tick = NOW
        assert cli.handle_option_performance_command(parse_args(args)) == local
        check()


@pytest.mark.parametrize("known", [False, True])
def test_disputed_partial_sale_cannot_be_shown_as_no_open_impact(tmp_path, monkeypatch, known):
    from test_evaluation_inventory_proof import direct_sale
    from test_evaluation_phase1 import BATCH

    writer, _, evidence = bound(tmp_path, monkeypatch, mixed=True)
    facts = json.loads(evidence.read_text())
    for row in facts["supplemental_valuation_marks"]:
        if row["effective_at_ms"] == END:
            row["price"] = 91
    evidence.write_text(json.dumps(facts))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    writer.upsert_assigned_stock_event(direct_sale(day=26, shares=10, price="90",
        target_stock_lot_id=BATCH if known else "missing"))
    text = control("us")
    assert "已完成交易胜率 100.00%（1/1）" in text
    page, _ = call_bot({**YTD, "config_key": "us", "account": "lx"})
    q = page["homepage"][0]["trade_quality"]
    if known:
        assert "当前盈利交易占比 50.00%（1/2）" in text and "未平仓影响 -50.00 个百分点" in text
        assert q["open_losses"] == 1 and not q["pending_n"]
    else:
        assert "当前盈利交易占比 100.00%（1/1）" in text and "仅可核样本" in text
        assert "未平仓影响待核（可核样本差 +0.00 个百分点）" in text and "未平仓影响 +0.00" not in text
        assert q["pending_n"] == q["holding_pending_n"] == 1 and not q["open_n"]
        assert "持仓状态待核 1" in text


@pytest.mark.parametrize(("large", "paired_groups", "extra", "held"), [
    (False, False, 0, 0), (True, False, 0, 0), (True, True, 0, 0), (True, True, 1, 0), (True, True, 2, 0),
    (True, True, 2, 10), (True, True, 2, 10000)])
def test_two_account_dense_page_with_uncertain_stock_keeps_real_cutoff_and_both_rates(
        tmp_path, monkeypatch, large, paired_groups, extra, held):
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from test_evaluation_branch_rates import mark
    from test_evaluation_collateral import cash, when
    from test_evaluation_cutoff import HK, TICK, NOW, book, control_screen
    from test_evaluation_inventory_proof import direct_sale

    config, evidence, clock = _dense_ledger(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    facts = json.loads(evidence.read_text())
    other = {**HK, "account": "sy", "physical_account_ref": "fixture-other"}
    facts["physical_account_bindings"].append(other)
    facts["custody_observations"] += [book(TICK, **other, positions=[], snapshot_id="other"),
                                      cash(6, 1000, 1000, currency="HKD")]
    series, = facts["strategy_daily_returns"]
    series["physical_accounts"].append({"account": "sy", "broker": "futu"})
    series["scope_evidence_refs"] = ["synth-both"]
    facts["corporate_actions_and_income"].append(linked_income("open-put", 43, 10, currency="HKD",
                                                              attribution_verified=False))
    opened = option("alive", "open", 3, symbol="02015", currency="HKD",
                    price="12.3456" if large else 4, contracts=20 if large else 1)
    writer.upsert_trade_event(opened)
    if large:
        writer.upsert_trade_event(option("small", "open", 3, symbol="02016", price=3, currency="HKD"))
    if paired_groups:
        from test_evaluation_paired_branches import paired, exit_leg
        fee = "1.728333" if extra else "0"
        for family, symbol, open_symbol in (("csp_lc", "00702.HK", "00708.HK"), ("cc_lp", "00703.HK", "00709.HK")):
            for leg in paired(writer, family, currency="HKD", prefix=family, symbol=symbol,
                              count=30 if held else 10 if extra else 1, fee=fee):
                exit_leg(writer, leg, fee=fee)
            if held:
                paired(writer, family, currency="HKD", prefix=family + "-held", start=12,
                       symbol=open_symbol, count=held, fee=fee)
        for index in range(extra):
            source = "extra-" + str(index)
            args = {"symbol": f"020{18 + index}", "currency": "HKD"}
            writer.upsert_trade_event(option(source, "open", 1, price=4, **args))
            writer.upsert_trade_event(option(source + "-x", "close", 4, target=source, price=3, fee=".231145", **args))
    facts["supplemental_valuation_marks"].append({**mark(opened, 1, TICK), "balance_boundary": "after_events"})
    evidence.write_text(json.dumps(facts))
    writer.upsert_assigned_stock_event(direct_sale(stock_event_id="partial-uncertain", day=27,
        currency="HKD", symbol="00888", shares=10, target_stock_lot_id="unknown"))
    args = ["option-performance", "report", "--config-key", "hk", "--basis", "evaluation"]
    request = {"basis": "evaluation", "config_key": "hk"}
    if large:
        args += ["--broker", "futu"]
        request["broker"] = "futu"
    with writer._connect() as conn:
        before = list(conn.iterdump())
    reference = cli.handle_option_performance_command(parse_args([*args, "--evidence-file", str(evidence)]))
    assert reference["period"]["valuation_end_at_ms"] == TICK
    hk, us = reference["homepage"]
    assert (hk["currency"], us["currency"]) == ("HKD", "USD")
    delta = ("3.33", "2.38", "1.79")[extra] if paired_groups else "8.33"
    wins = 4 + extra if paired_groups else 2
    rates({"homepage": [hk]}, (wins, wins + 1), (wins + 1, wins + 2), delta)

    def verify():
        clock.tick = NOW
        first, model = call_bot(request)
        assert first == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)[0]
        row, = first["homepage"]
        q, view = row["trade_quality"], row["behavior"]
        assert q["holding_pending_n"] == 1 and q["pending_n"] == 2
        assert q["open_pending_n"] == 2 + int(large) + 2 * bool(held)
        if held:
            assert (view["lots"], view["contracts"], val(view, "known_subtotal")) == (
                21, 192 if held == 10 else 40152, Decimal("-66387.122044"))
            assert row["capital_efficiency"]["allocated_return"]["missing_reasons"] == ["pool_history_missing"]
            assert q["sample_only"] is True
            assert first["detail"]["view"] == "overview" and first["pagination"]["has_more"]
            legs = {r["leg"]: r for g in row["by_group"] for r in g.get("legs", ())}
            assert {k: val(v, "verified_subtotal") for k, v in legs.items()} == {
                "csp": Decimal("89996.543334"), "cc": Decimal("89996.543334"),
                "long_call": Decimal("-135003.456666"), "long_put": Decimal("-135003.456666")}
            assert all(r.get("net_pnl", {}).get("value") is None for r in legs.values())
        assert q["open_wins"] == 1 and val(view, "known_subtotal") == val(hk["behavior"], "known_subtotal")
        assert row["risk"]["collateral"]["first_observed_at_ms"] == when(6)
        assert row["risk"]["sharpe"]["missing_interval_count"] == 5
        assert view["by_opening"]["unlinked"]["missing_sources"] == 1
        assert len(view["by_behavior"]) == 4 and model["homepage"] == first["homepage"]
        for key in ("completed_win_rate", "current_profit_share"):
            for field in ("numerator", "denominator"):
                assert q[key][field] == hk["trade_quality"][key][field]
        screen = control_screen("hk", "/income 评价").response_text
        assert "持仓状态待核 1" in screen and f"未平仓影响待核（可核样本差 +{delta} 个百分点）" in screen
        if paired_groups:
            assert sum(len(s.get("legs", ())) for s in row["by_group"]) == 4
            loss = "已核小计 -135,003.456666" if held else "-45,003.456666" if extra else "-4,500"
            assert all(name + " " + loss in screen for name in ("Long Call", "Long Put"))
        assert screen.count("已完成交易胜率") == screen.count("当前盈利交易占比") == 2
        clock.tick += 7500
        follow = dict(request, cursor=model["next_cursor"])
        second, visible = call_bot(follow)
        assert second == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(follow)[0]
        assert second["homepage"][0]["currency"] == "USD" and not second["next_cursor"]
        for page in (first, model, second, visible):
            assert len(json.dumps(page, ensure_ascii=False).encode()) <= 6000
            assert page["period"] == reference["period"]
            assert page["quality"]["input_digest"] == reference["quality"]["input_digest"]

    verify()
    server = query_http.create_performance_query_server(config_key="hk", config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "unused"))
        clock.tick = NOW
        assert cli.handle_option_performance_command(parse_args(args)) == reference
        verify()
    with writer._connect() as conn:
        assert list(conn.iterdump()) == before
