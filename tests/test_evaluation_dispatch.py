"""Bound fixture evidence and the original local/remote dispatch contracts."""
import json
from pathlib import Path
import time

import pytest

from src.application import query_cursor
from src.application.agent_tools import positions
from src.application.agent_tool_contracts import AgentToolError
from src.application.bot.control.command_parser import parse_bot_control_command
from src.application.tool_execution import execute_tool
from src.application.bot.control.contracts import BotInboundRequest, ControlCommand
from src.application.bot.control.inbound_control import execute_explicit_control
from src.application.ledger.read_only_evidence import open_performance_query_repo
from src.application.performance import query, query_http
from src.application.performance.query_contracts import PerformanceQueryError
from src.infrastructure.option_performance_client import query_option_performance
from src.interfaces.cli import option_performance as cli
from src.interfaces.cli.main import parse_args
from test_evaluation_phase1 import START, END, example, option, val
from test_performance_query_service import TOKEN, _running, _request

TOOL = "option_performance_report"
YTD = {"basis": "evaluation", "as_of_date": "2026-01-30"}


def bound(tmp_path, monkeypatch, *, market="us", **kwargs):
    from src.application import agent_tool_config
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.delenv("OM_PERFORMANCE_SERVICE_URL", raising=False)
    monkeypatch.delenv("OM_PERFORMANCE_EVIDENCE_FILE", raising=False)
    monkeypatch.setattr(query_cursor, "_key", lambda: "synthetic-cursor-key")
    writer, facts = example(tmp_path, **kwargs)
    cfg = {"accounts": ["lx", "sy"], "portfolio": {}}
    path = tmp_path / f"config.{market}.json"
    monkeypatch.setattr(agent_tool_config, "load_runtime_config", lambda **kw: (path, cfg))
    evidence = tmp_path / "evaluation.json"
    evidence.write_text(json.dumps(facts))
    for module in (positions, cli, query_http):
        monkeypatch.setattr(module, "load_runtime_config", lambda **kw: (path, cfg))
        monkeypatch.setattr(module, "resolve_public_data_config_path", lambda *a: tmp_path / "data.json")
    for module in (positions, cli):
        monkeypatch.setattr(module, "open_performance_query_ledger_from_data_config",
                            lambda **kw: (writer.db_path, open_performance_query_repo(writer.db_path)))
    return writer, path, evidence


def call_bot(payload):
    request = {"config_key": "us", **payload}
    if request.get("basis") == "evaluation" and not request.get("period") and not request.get("window_kind"):
        request["period"] = "ytd"
    response = execute_tool(TOOL, request)
    assert response["ok"], response.get("error")
    return response["data"], response["data"]


@pytest.mark.parametrize("market", ["us", "hk"])
def test_real_cli_http_agent_bot_and_control_share_digest(tmp_path, monkeypatch, market):
    writer, config, evidence = bound(tmp_path, monkeypatch, market=market)
    clone = tmp_path / "copied.json"
    clone.write_text(json.dumps(json.loads(evidence.read_text()), sort_keys=True, indent=2))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(clone))
    args = ["option-performance", "report", "--config-key", market, "--basis", "evaluation", "--as-of-date", "2026-01-30"]
    payload = {**YTD, "config_key": market}
    with writer._connect() as conn:
        before = list(conn.iterdump())
    cli_result = cli.handle_option_performance_command(parse_args(args + ["--evidence-file", str(evidence)]))
    local = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0]
    assert local["primary_view"] == cli_result["primary_view"] == "behavior"
    assert val(local["homepage"][0]["behavior"], "net_pnl") == 154
    assert local["homepage"][0]["risk"]["collateral"]["opening"]["unknown"] == 2
    assert cli_result["period"]["kind"] == local["period"]["kind"] == "ytd"
    assert cli_result["period"]["effective_start_at_ms"] == START
    assert cli_result["period"]["effective_end_exclusive_at_ms"] == END
    assert local["quality"]["input_digest"] == cli_result["quality"]["input_digest"]
    assert val(local["homepage"][0]["earnings"], "net_pnl") == 154
    assert len(json.dumps(local, ensure_ascii=False).encode()) <= 6000
    assert "accounting" not in local and "perspectives" not in local
    assert str(tmp_path) not in json.dumps(local)
    bot_local, observed = call_bot(payload)
    assert bot_local == local
    assert observed["homepage"] == local["homepage"]
    assert observed["primary_view"] == "behavior"
    assert "terminated_option_net_income" not in observed
    server = query_http.create_performance_query_server(config_key=market, config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "never-open-this"))
        remote = query_option_performance(payload, url=url, token=TOKEN)[0]
        assert remote == cli_result
        assert cli.handle_option_performance_command(parse_args(args)) == cli_result
        assert positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0] == local
        remote_bot, observation = call_bot(payload)
        assert remote_bot == local and observation["homepage"] == observed["homepage"]
        control = execute_explicit_control(ControlCommand(TOOL, YTD),
            request=BotInboundRequest(text="/income 评价", sender_id="synthetic", config_key=market),
            command_id="test-evaluation", operation_store=None)
        assert control.ok and control.payload == {**payload, "period": "ytd"}
        assert control.response_text.index("交易行为") < control.response_text.index("策略归属")
        assert all(t in control.response_text for t in ("卖 Put", "卖 Call", "担保批数", "存续", "未知 2"))
        for item in ("YTD", "2026-01-30", "USD", "策略净损益 +154", "CSP +97", "CC +57",
                     "6,300", "9,450", "2.44%", "1.63%", "20/30", "完整周期 1", "未结束 1",
                     "已完成交易胜率 100.00%（1/1）", "当前盈利交易占比 100.00%（2/2）",
                     "未平仓影响 +0.00 个百分点", "未平仓 · 盈利 1 · 亏损 0 · 打平 0 · 待核 0"):
            assert item in control.response_text
        assert not any(label in control.response_text for label in ("开仓批次", "+254", "+354", "Wheel"))
        trade = {**payload, "eval_view": "trade", "eval_symbol": "SYNTH", "eval_strategy": "cc"}
        data = query_option_performance(trade, url=url, token=TOKEN)[0]
        assert data["quality"]["input_digest"] == local["quality"]["input_digest"]
        row, = data["detail"]["rows"]
        assert row["fact_id"] == "option:cc" and val(row, "value") == 57
        detail, model = call_bot(trade)
        assert detail["rows"] == [row]
        assert model["rows"] == [row]
        cc = execute_explicit_control(ControlCommand(TOOL, trade),
            request=BotInboundRequest(text="/income 评价 交易 CC symbol=SYNTH", sender_id="synthetic", config_key=market),
            command_id="test-detail", operation_store=None)
        assert "SYNTH CC" in cc.response_text and "+57" in cc.response_text
        assert "开仓批次" not in cc.response_text
        for illegal in ("evidence_file", "evaluation_evidence_file", "config_path", "data_config"):
            assert _request(url, {**payload, illegal: "forbidden"})[0] == 400
        for legacy, field in (("terminated", "terminated_option_net_income"),
                              ("opening_cohort", "option_net_cashflow"), ("cashflow", "period_option_net_cashflow")):
            result = query_option_performance({**payload, "basis": legacy, "period": "ytd"}, url=url, token=TOKEN)[0]
            assert result["schema_version"] == "option_performance.report.v4" and result["basis"] == legacy
            amounts = result[field]["by_currency"]["USD"]
            assert (amounts if legacy == "terminated" else amounts["total"])["amount"] == 254
            # Selecting the option account alone excludes the active purchase in the other account.
            without_active = query_option_performance({**payload, "basis": legacy, "period": "ytd",
                                                         "account": "lx"}, url=url, token=TOKEN)[0]
            assert amounts == without_active[field]["by_currency"]["USD"]
    with writer._connect() as conn:
        assert list(conn.iterdump()) == before


def test_command_and_bot_model_selectors_before_safe_defaults(tmp_path, monkeypatch):
    _, _, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    parse = lambda text: parse_bot_control_command(text).arguments
    assert parse("/income") == {"period": "mtd"}
    assert parse("/income 评价") == {"period": "ytd", "basis": "evaluation"}
    for label, view in (("行为", "behavior"), ("担保", "collateral")):
        assert parse(f"/income 评价 {label}") == {"period": "ytd", "basis": "evaluation", "eval_view": view}
    assert parse("/income 评价 本月 交易 CC symbol=nvda") == {
        "period": "mtd", "basis": "evaluation", "eval_view": "trade", "eval_strategy": "cc", "eval_symbol": "NVDA"}
    for supplied, kind in (({}, "ytd"), ({"period": "mtd"}, "mtd"), ({"period": "week"}, "week"),
                           ({"period": "rolling30"}, "rolling30"), ({"period": "quarter"}, "quarter")):
        data, _ = call_bot({**YTD, **supplied})
        assert data["period"]["kind"] == kind
    exact = {"basis": "evaluation", "window_kind": "statement", "start_at_ms": START, "end_at_ms": END}
    data, _ = call_bot(exact)
    assert val(data["homepage"][0]["earnings"], "net_pnl") == 154
    with pytest.raises(Exception, match="(period|window)"):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**exact, "period": "ytd"})
    for key in ("evidence_file", "evaluation_evidence_file"):
        with pytest.raises(Exception, match="(evidence|unsupported)"):
            positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**YTD, key: "/forbidden"})


@pytest.mark.parametrize("payload", [{"eval_view": "trade"}, {"basis": "evaluation", "view": "summary"},
    {"basis": "evaluation", "eval_view": "08"}, {"basis": "evaluation", "eval_strategy": "wheel"},
    {"basis": "evaluation", "eval_view": "strategy", "eval_symbol": "NVDA"}, {"period": "day"}])
def test_scope_and_legacy_filters_are_not_silently_dropped(payload):
    with pytest.raises(PerformanceQueryError):
        query.normalize_option_performance_request(payload, normalize_broker=positions.normalize_broker)


def test_inception_requires_every_selected_scope(tmp_path, monkeypatch):
    _, _, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    raw = json.loads(evidence.read_text())
    request = {**YTD, "period": "inception"}
    for binding in raw["physical_account_bindings"]:
        with pytest.raises(AgentToolError, match="inception"):
            positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)
        binding.update(strategy_inception_at_ms=START, strategy_history_complete_verified=True,
                       strategy_inception_evidence_refs=["start-proof"])
        evidence.write_text(json.dumps(raw))
    data, _ = call_bot(request)
    assert data["period"]["effective_start_at_ms"] == START
    assert val(data["homepage"][0]["earnings"], "net_pnl") == 154
    # Identical duplicate binding is idempotent.
    raw["physical_account_bindings"].append(dict(raw["physical_account_bindings"][0]))
    evidence.write_text(json.dumps(raw))
    assert call_bot(request)[0]["period"]["effective_start_at_ms"] == START
    # Conflicting binding on the same (account, broker, currency) fails closed.
    raw["physical_account_bindings"][-1]["strategy_inception_at_ms"] = START + 86_400_000
    evidence.write_text(json.dumps(raw))
    with pytest.raises(AgentToolError, match="inception"):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)
    # Blank inception evidence refs fail closed.
    raw["physical_account_bindings"].pop()
    raw["physical_account_bindings"][0]["strategy_inception_evidence_refs"] = ["   "]
    evidence.write_text(json.dumps(raw))
    with pytest.raises(AgentToolError, match="inception"):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)


def test_bot_signed_trade_continuation_is_bounded_and_invalidates_on_evidence_change(tmp_path, monkeypatch):
    writer, _, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    for n in range(9):
        writer.upsert_trade_event(option(f"trial{n}", "open", 12, price=".5", symbol="FOO"))
        writer.upsert_trade_event(option(f"end{n}", "close", 15, price=".2", symbol="FOO", target=f"trial{n}"))
    request = {**YTD, "eval_view": "trade", "config_key": "us", "eval_symbol": "FOO"}
    payload = dict(request)
    seen = []
    first = None
    for _ in range(10):
        data, observed = call_bot(payload)
        assert len(json.dumps(data, ensure_ascii=False).encode()) <= 5000
        assert data["pagination"]["matched_count"] == 9 and data["rows"]
        assert data["next_cursor"] == observed["next_cursor"]
        seen += [r["fact_id"] for r in data["rows"]]
        if not data["next_cursor"]:
            break
        first = first or data["next_cursor"]
        payload["cursor"] = observed["next_cursor"]
    assert first and sorted(seen) == [f"option:trial{n}" for n in range(9)]
    with pytest.raises(AgentToolError, match="cursor"):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**request, "cursor": first, "eval_symbol": "SYNTH"})
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1"}))
    with pytest.raises(AgentToolError, match="cursor"):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**request, "cursor": first})


def test_inbound_direction_amount_keeps_intent_and_legacy_income_separate(tmp_path, monkeypatch):
    _, _, evidence = bound(tmp_path, monkeypatch, extra=True, capital=False)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))

    def read(text, args):
        command = parse_bot_control_command(text)
        result = execute_explicit_control(ControlCommand(TOOL, {**command.arguments, **args}),
            request=BotInboundRequest(text=text, sender_id="synthetic", config_key="us"),
            command_id="test-inbound-display", operation_store=None)
        assert result.ok
        return result.response_text

    at = {"as_of_date": "2026-01-30"}
    screen = read("/income 评价", at)
    assert "交易行为 · 3 批 3 张" in screen and "期间损益 +184" in screen
    assert "卖 Put" in read("/income 评价 行为", at)
    assert "开仓 未知 · 存续 未知" in read("/income 评价 担保", at)
    assert "开仓方向 3 批 3 张" in screen and "原凭证 2 批 2 张" in screen
    assert "策略净损益 +184" in screen and "待核 +30" not in screen
    # The verified branches can both be profitable (100.00%) even when the
    # capital return is unknown. No unavailable return may be rendered as zero.
    assert "0.00%" not in screen.split("已完成交易胜率")[0]
    assert "已完成交易胜率 100.00%（2/2）" in screen and "当前盈利交易占比 100.00%（3/3）" in screen
    assert "独立日收益" in screen or "independent_strategy_daily_returns_missing" in screen
    assert "缺占用" in screen or "strategy_occupation_history_missing" in screen
    assert "EXTRA" not in read("/income 评价 待核", at)
    income = read("/income", at)
    assert "已终结期权净收益" in income and "策略净损益" not in income


def test_multi_currency_homepage_pages_without_mixing_hk_and_us(tmp_path, monkeypatch):
    from dataclasses import replace
    writer, _, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    for event in (
        option("hk-put", "open", 10, currency="HKD", symbol="HK.00700", price="1.10", fee="3"),
        option("hk-buy", "close", 13, currency="HKD", symbol="HK.00700", target="hk-put", price=".1", fee="2"),
    ):
        writer.upsert_trade_event(replace(event, multiplier=500))
    for event in (option("third", "open", 9, currency="CNY", symbol="SYNTHA", price="1.1"),
                  option("exit", "close", 27, currency="CNY", symbol="SYNTHA", target="third", price=".1")):
        writer.upsert_trade_event(event)
    seen = {}
    payload = dict(YTD)
    for _ in range(3):
        data, observed = call_bot(payload)
        assert data["homepage"] and data["homepage"] == observed["homepage"]
        assert len(json.dumps(data, ensure_ascii=False).encode()) <= 6000
        assert data["pagination"]["matched_count"] == 3
        for row in observed["homepage"]:
            assert row["currency"] not in seen
            seen[row["currency"]] = val(row["earnings"], "net_pnl")
        if not data["next_cursor"]:
            break
        payload["cursor"] = observed["next_cursor"]
    assert seen == {"USD": 154, "HKD": 495, "CNY": 100}


def test_performance_read_keeps_behavior_and_earnings(tmp_path, monkeypatch):
    _, _, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    _, data = call_bot(YTD)
    assert data["period"]["kind"] == "ytd"
    assert val(data["homepage"][0]["earnings"], "net_pnl") == 154
    assert data["primary_view"] == "behavior" and val(data["homepage"][0]["behavior"], "net_pnl") == 154
    assert "accounting" not in data and "option_net_cashflow" not in data


@pytest.mark.parametrize("market", ["hk", "us"])
@pytest.mark.parametrize("view", ["behavior", "collateral"])
def test_evaluation_drills_have_the_same_local_and_remote_evidence(tmp_path, monkeypatch, market, view):
    from test_evaluation_behavior import BOOK, snapshot
    from test_evaluation_collateral import cash, stock
    _, config, evidence = bound(tmp_path, monkeypatch, market=market, mixed=True, extra=True)
    facts = json.loads(evidence.read_text())
    facts["physical_account_bindings"] = [BOOK]
    facts["supplemental_valuation_marks"] = []
    facts["custody_observations"] = [snapshot(), cash(10, 9500), cash(11, 6300, 6300), stock(21, 100, 150)]
    evidence.write_text(json.dumps(facts))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    args = ["option-performance", "report", "--config-key", market, "--basis", "evaluation",
            "--as-of-date", "2026-01-30", "--eval-view", view]
    payload = {**YTD, "eval_view": view, "config_key": market}
    if view == "collateral":
        args.extend(["--eval-symbol", "SYNTH", "--eval-strategy", "cc"])
        payload.update(eval_symbol="SYNTH", eval_strategy="cc")
    cli_data = cli.handle_option_performance_command(parse_args([*args, "--evidence-file", str(evidence)]))
    local, model = call_bot(payload)
    assert local == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0]
    assert local["primary_view"] == cli_data["primary_view"] == model["primary_view"] == "behavior"
    assert cli_data["quality"]["input_digest"] == local["quality"]["input_digest"]
    assert "fixture-account" not in json.dumps(cli_data) and "free_cash" not in json.dumps(model)
    assert val(cli_data["homepage"][0]["behavior"], "net_pnl") == 184
    if view == "collateral":
        row, = cli_data["detail"]["rows"]
        assert row["behavior"] == "sell_call" and row["opening"] == "sufficient" and row["lifetime"] == "unknown"
        assert model["rows"][0]["open_event_id"] == row["open_event_id"]
    else:
        assert {row["behavior"]: val(row, "net_pnl") for row in cli_data["detail"]["rows"]} == {
            "sell_put": 127, "sell_call": 57}
        assert model["rows"][0]["behavior"] == "sell_put"
    server = query_http.create_performance_query_server(config_key=market, config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "not-a-file"))
        assert cli.handle_option_performance_command(parse_args(args)) == cli_data
        assert query_option_performance(payload, url=url, token=TOKEN)[0] == cli_data
        assert call_bot(payload) == (local, model)
        assert _request(url, {**YTD, "eval_view": "behavior", "eval_symbol": "SYNTH",
                              "config_key": market})[0] == 400


@query.option_performance_report_now_ms(END - 1)
def test_current_multicurrency_page_delivers_all_directions_and_gaps_once(tmp_path, monkeypatch):
    writer, _, evidence = bound(tmp_path, monkeypatch, mixed=True, extra=True)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    for currency, symbol in (("USD", "OTHER"), ("HKD", "HK.00700")):
        for side in ("long", "short"):
            for kind in ("put", "call"):
                writer.upsert_trade_event(option(currency + side + kind, "open", 4, currency=currency, symbol=symbol,
                    price="1", side=side, option_type=kind, strategy=None))
    for view in ("overview", "gaps", "behavior", "collateral"):
        request = {"basis": "evaluation", "eval_view": view}
        seen, gaps, times = [], [], set()
        for _ in range(20):
            data, model = call_bot(request)
            times.add((data["period"]["effective_end_exclusive_at_ms"], data["quality"]["input_digest"]))
            assert len(json.dumps(data, ensure_ascii=False).encode()) <= (6000 if view == "overview" else 5000)
            assert len(json.dumps(model, ensure_ascii=False).encode()) <= 6000
            seen.extend(model["homepage" if view == "overview" else "rows"])
            gaps.extend(model["detail"].get("metric_gaps", ()))
            if not model.get("next_cursor"):
                break
            request["cursor"] = model["next_cursor"]
        assert not data.get("next_cursor") and len(times) == 1
        if view == "overview":
            assert [r["currency"] for r in seen] == ["HKD", "USD"]
            assert all(len(r["behavior"]["by_behavior"]) == 4 for r in seen)
        if view == "gaps":
            assert len(seen) == len({r["fact_id"] for r in seen}) == data["detail"]["count"]
            assert len(gaps) == len({(g["currency"], g["indicator"]) for g in gaps}) == data["detail"]["metric_gap_count"]
        if view == "behavior":
            assert len(seen) == len({(r["currency"], r["behavior"]) for r in seen}) == 8
        if view == "collateral":
            assert len(seen) == len({r["open_event_id"] for r in seen}) == 11
    for label in ("/income 评价", "/income 评价 行为"):
        control = execute_explicit_control(parse_bot_control_command(label),
            request=BotInboundRequest(text=label, sender_id="synthetic", config_key="us"),
            command_id="two-markets", operation_store=None)
        assert control.ok and not control.result["data"]["next_cursor"]
        assert all(c in control.response_text for c in ("HKD", "USD", "卖 Put", "买 Call"))

    # An intervening write invalidates the signed continuation. Never splice
    # a new currency page into an older screen.
    def changed(name, payload):
        if payload.get("cursor"):
            return {"ok": False, "error": {"code": "INPUT_ERROR"}}
        return {"ok": True, "data": positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0]}

    control = execute_explicit_control(parse_bot_control_command("/income 评价"),
        request=BotInboundRequest(text="/income 评价", sender_id="synthetic", config_key="us"),
        command_id="stale", operation_store=None, execute_tool_fn=changed)
    assert control.ok and control.result["data"]["next_cursor"] and "1/2" in control.response_text


@pytest.mark.parametrize("missing_days", [0, 3, 30])
@query.option_performance_report_now_ms(END - 1)
@query_cursor.query_cursor_now((END - 1) // 1000)
def test_current_lx_home_with_all_four_directions_missing_fees_and_stock_is_replayable(tmp_path, monkeypatch, missing_days):
    from dataclasses import replace
    from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from test_evaluation_inventory_proof import direct_sale, settlement
    from test_evaluation_collateral import BOOK, DAY, cash
    from test_evaluation_strategy_sharpe import daily_facts
    _, _, evidence = bound(tmp_path, monkeypatch, mixed=True)
    writer = SQLiteOptionPositionsRepository(tmp_path / "missing.sqlite3")
    for module in (positions, cli):
        monkeypatch.setattr(module, "open_performance_query_ledger_from_data_config",
                            lambda **kw: (writer.db_path, open_performance_query_repo(writer.db_path)))

    def missing(event):
        return replace(event, raw_payload={**event.raw_payload, "fee_provenance":
                       {"basis": "missing", "source": "synthetic", "reason": "not reported"}})

    hk = dict(currency="HKD", expiration="2027-01-29")
    for name, side, kind, symbol in [("sp", "short", "put", "00700"), ("sc", "short", "call", "00941"),
                                     ("lp", "long", "put", "00005"), ("lc", "long", "call", "09988")]:
        writer.upsert_trade_event(missing(option(name, "open", 4, symbol=symbol, side=side, option_type=kind,
                                                 price="1", **hk)))
    writer.upsert_trade_event(option("assign", "assignment", 8, symbol="00700", target="sp",
                                     settlement={**settlement("buy"), "currency": "HKD"}, **hk))
    writer.upsert_trade_event(missing(option("exit", "close", 9, option_type="call", symbol="00941",
                                             price="1", target="sc", **hk)))
    writer.upsert_trade_event(option("usd", "open", 2, symbol="AAPL", price="1", strategy=None, expiration="2027-01-29"))
    request = {"basis": "evaluation", "account": "lx", "config_key": "us"}
    if missing_days:
        writer.upsert_assigned_stock_event(direct_sale(target_stock_lot_id=assigned_stock_lot_id_for_event("assign"),
            currency="HKD", symbol="00700", shares=50, fees="0", fee_provenance={
                "basis": "estimated", "source": "synthetic", "reason": "unknown", "amount": "2.404169"}))
        series, rates = daily_facts([START + i * DAY for i in range(31)], currency="HKD")
        for item in series["observations"][:missing_days] + rates[:missing_days]:
            item.pop("evidence_refs")
        evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1",
            "physical_account_bindings": [{**BOOK, "currency": "HKD"}], "strategy_daily_returns": [series],
            "risk_free_rate_series": rates, "custody_observations": [{**cash(4, 0, 0), "currency": "HKD"}]}))
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    first, model = call_bot(request)
    assert first["period"]["effective_end_exclusive_at_ms"] == END
    assert first["period"]["freshness_status"] == "current"
    assert first["homepage"][0]["behavior"]["missing_lots"] == 4
    assert len(first["homepage"][0]["behavior"]["by_behavior"]) == 4
    if not missing_days:
        assert "actual_open_fee_missing" in first["homepage"][0]["behavior"]["net_pnl"]["missing_reasons"]
    else:
        assert first == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)[0]
        home, = first["homepage"]
        assert home["behavior"]["net_pnl"]["missing_reason_count"] > 1
        assert home["behavior"]["estimated_stock_sale_fees"]["value"] == "2.404169"
        sharpe = home["risk"]["sharpe"]
        assert sharpe["value"] is None and sharpe["missing_interval_count"] == missing_days
        assert len(sharpe["missing_intervals"]) < missing_days
        gaps = {**request, **first["detail"]["gap_query"]}
        intervals, reasons = [], set()
        for _ in range(20):
            page, visible = call_bot(gaps)
            assert len(json.dumps(page, ensure_ascii=False).encode()) <= 5000
            reasons.update(reason for r in visible["rows"] for reason in r.get("reasons", []))
            for record in visible["detail"]["metric_gaps"]:
                if record["indicator"] == "strategy_sharpe" and record["currency"] == "HKD":
                    assert record["missing_interval_count"] == missing_days
                    intervals.extend(record["missing_intervals"])
            if not page.get("next_cursor"):
                break
            gaps["cursor"] = page["next_cursor"]
        assert [r["start_at_ms"] for r in intervals] == series["daily_cutoffs_ms"][:missing_days]
        assert all(len(r["missing_reasons"]) == 2 for r in intervals)
        assert {"actual_open_fee_missing", "actual_close_fee_missing"} <= reasons
    assert model["next_cursor"] == first["next_cursor"] and first["next_cursor"]
    cursor = first["next_cursor"]
    with (
        query.option_performance_report_now_ms(END + 10000),
        query_cursor.query_cursor_now((END + 10000) // 1000),
    ):
        second, follow = call_bot({**request, "cursor": cursor})
    assert not second["next_cursor"] and first["period"] == second["period"]
    assert first["quality"] == second["quality"]
    assert [r["currency"] for r in first["homepage"] + second["homepage"]] == ["HKD", "USD"]
    for row in (first, model, second, follow):
        serialized = json.dumps(row, ensure_ascii=False)
        assert len(serialized.encode()) <= 6000 and "option:sp" not in serialized
    for command in ("/income lx 评价", "/income 评价"):
        screen = execute_explicit_control(parse_bot_control_command(command),
            request=BotInboundRequest(text=command, sender_id="synthetic", config_key="us"),
            command_id="split-current", operation_store=None)
        assert screen.ok and not screen.result["data"]["next_cursor"]
        assert all(s in screen.response_text for s in ("HKD", "USD", "缺项 4 批", "买 Put"))
        if missing_days:
            assert "2.404169" in screen.response_text
    for change in ({"account": "sy"}, {"cursor": "X" + cursor[1:]}):
        with pytest.raises(AgentToolError, match="cursor"):
            positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**request, "cursor": cursor, **change})
    writer.upsert_trade_event(option("change", "open", 3, symbol="NEW", price="1"))
    with pytest.raises(AgentToolError, match="cursor"):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**request, "cursor": cursor})


@pytest.mark.parametrize("kind, last", [("statement", END), ("observation", END - 1)])
def test_exact_cutoff_checks_the_last_included_instant(kind, last):
    request = {"basis": "evaluation", "window_kind": kind, "start_at_ms": START, "end_at_ms": last}
    query.normalize_option_performance_request(request, normalize_broker=positions.normalize_broker, now_ms=END - 1)
    with pytest.raises(PerformanceQueryError, match="future"):
        query.normalize_option_performance_request({**request, "end_at_ms": last + 1},
                                                  normalize_broker=positions.normalize_broker, now_ms=END - 1)


@query.option_performance_report_now_ms(END - 1)
def test_risk_only_currency_reaches_bot_before_a_prior_call_delivers(tmp_path, monkeypatch):
    from test_evaluation_collateral import BOOK, settlement, stock, when
    writer, _, evidence = bound(tmp_path, monkeypatch, mixed=True, capital=False)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    args = dict(option_type="call", strike="100", expiration="2025-12-29")
    writer.upsert_trade_event(option("prior", "open", -6, price="1", **args))
    writer.upsert_trade_event(option("x", "assignment", -3, target="prior", **args,
                                   settlement={**settlement("sell"), "trade_time_ms": when(2)}))
    evidence.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1",
        "physical_account_bindings": [BOOK], "custody_observations": [stock(1, 0, 0)]}))
    at = {"as_of_date": "2026-01-02"}
    data, model = call_bot({**at, "basis": "evaluation", "account": "lx"})
    for output in (data, model):
        home, = output["homepage"]
        assert home["collateral_only"] and home["risk"]["collateral"]["lifetime"]["insufficient_observed"] == 1
        assert home["behavior"]["known_subtotal"]["value"] is home["earnings"]["net_pnl"]["value"] is None
    cmd = "/income lx 评价"
    result = execute_explicit_control(ControlCommand(TOOL, {**parse_bot_control_command(cmd).arguments, **at}),
        request=BotInboundRequest(text=cmd, sender_id="synthetic", config_key="us"),
        command_id="prior-obligation", operation_store=None)
    assert result.ok and "USD" in result.response_text and "观测不足 1" in result.response_text
    assert "期间损益 +0" not in result.response_text and "策略净损益 +0" not in result.response_text


def test_gap_heavy_currency_stays_whole_and_links_to_the_full_gap_list(tmp_path, monkeypatch):
    from src.application.agent_tools.performance_presentation import present_option_performance
    from test_evaluation_phase1 import report
    writer, _, evidence = bound(tmp_path, monkeypatch, mixed=True, extra=True)
    data = report(writer, json.loads(evidence.read_text()), accounts=("lx",))
    reasons = ["synthetic_missing_input_" + str(i) for i in range(40)]
    for row in data["homepage"]:
        for section in ("behavior", "earnings"):
            row[section]["net_pnl"] = {"value": None, "status": "paused_missing_evidence",
                                        "missing_reasons": reasons}
    screen, _, _ = present_option_performance(YTD, query=lambda _: (data, [], {}))
    assert len(json.dumps(screen, ensure_ascii=False).encode()) <= 6000
    assert screen["detail"]["gap_query"] == {"eval_view": "gaps"}
    home, = screen["homepage"]
    assert home["behavior"]["net_pnl"]["missing_reason_count"] == len(reasons)
    assert home["behavior"]["net_pnl"]["missing_reasons"] == reasons[:1]
    assert len(data["homepage"][0]["behavior"]["net_pnl"]["missing_reasons"]) == len(reasons)
    assert val(home["behavior"], "known_subtotal") == 184 and val(home["earnings"], "verified_subtotal") == 184


def test_remote_evaluation_shape_requires_behavior_even_if_empty(tmp_path, monkeypatch):
    from src.infrastructure.option_performance_client import _validate_business_page
    _, _, evidence = bound(tmp_path, monkeypatch)
    page = cli.handle_option_performance_command(parse_args(["option-performance", "report", "--basis", "evaluation",
                          "--as-of-date", "2026-01-30", "--evidence-file", str(evidence)]))
    _validate_business_page(page, YTD)
    home, = page["homepage"]
    for item in ({**home, "behavior": {}}, {**home, "risk": {"sharpe": {}}}):
        with pytest.raises(ValueError):
            _validate_business_page({**page, "homepage": [item]}, YTD)
    page["homepage"] = []
    _validate_business_page(page, YTD)
    page.pop("primary_view")
    with pytest.raises(ValueError):
        _validate_business_page(page, YTD)


@pytest.mark.parametrize("market", ["us", "hk"])
def test_main_and_agent_resolve_actual_generated_config_and_single_ledger(tmp_path, monkeypatch, capsys, market):
    """No substituted loader, URL client, data adapter, budget or service."""
    from src.application.agent_tool_config import resolve_runtime_config_path
    from src.application.agent_tools.runtime_helpers import resolve_public_data_config_path
    from src.application.config_yaml import build_yaml_runtime_config_file
    from src.application.ledger.queries import resolve_position_ledger_sqlite_path
    from src.interfaces.cli.main import main

    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.delenv("OM_PERFORMANCE_SERVICE_URL", raising=False)
    monkeypatch.delenv("OM_PERFORMANCE_EVIDENCE_FILE", raising=False)
    writer, facts = example(tmp_path, mixed=True)
    config = tmp_path / f"config.{market}.json"
    data = tmp_path / "data.json"
    evidence = tmp_path / "evidence.json"
    build_yaml_runtime_config_file(repo_root=root, market=market, config_path=root / "configs/examples/config.yaml.example",
                                   output_config_path=config)
    data.write_text("{}")
    evidence.write_text(json.dumps(facts))
    assert resolve_runtime_config_path(config_key=market).resolve() == config.resolve()
    for path in (data, resolve_public_data_config_path({}, {})):
        assert resolve_position_ledger_sqlite_path(base=root, data_config=path).resolve() == writer.db_path.resolve()
    args = ["option-performance", "report", "--config-key", market, "--basis", "evaluation",
            "--as-of-date", "2026-01-30", "--config-path", str(config), "--data-config", str(data)]
    capsys.readouterr()
    with writer._connect() as conn:
        before = list(conn.iterdump())
    assert main(args, discover_local=False) == 0
    native = json.loads(capsys.readouterr().out)
    assert native["quality"]["supplemental_evidence"] == "uncollected"
    assert native["homepage"][0]["earnings"]["net_pnl"]["value"] is None
    assert val(native["homepage"][0]["earnings"], "verified_subtotal") == 254
    assert main([*args, "--evidence-file", str(evidence)], discover_local=False) == 0
    full = json.loads(capsys.readouterr().out)
    assert val(full["homepage"][0]["earnings"], "net_pnl") == 154
    assert val(full["accounting"]["equity"]["accounts"][0], "net_pnl") == 354
    request = {**YTD, "config_key": market}
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    local = call_bot(request)[0]
    assert local["quality"]["input_digest"] == full["quality"]["input_digest"]
    server = query_http.create_performance_query_server(config_key=market, config_path=config, data_config=data,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        assert query_option_performance(request, url=url, token=TOKEN)[0] == full
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "not-available"))
        assert call_bot(request)[0] == local
        assert main(args[:8], discover_local=False) == 0
        assert json.loads(capsys.readouterr().out) == full
    with writer._connect() as conn:
        assert list(conn.iterdump()) == before


def test_strategy_sharpe_render_and_interval_gaps_reach_bot_and_http(tmp_path, monkeypatch):
    from test_evaluation_phase1 import DAY
    from test_evaluation_strategy_sharpe import daily_facts
    _, config, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    cutoffs = [START + (n + 2 * (n // 5)) * DAY for n in range(61)]
    series, rates = daily_facts(cutoffs)
    facts = json.loads(evidence.read_text())
    facts.update(strategy_daily_returns=[series], risk_free_rate_series=rates)
    request = {"basis": "evaluation", "window_kind": "statement", "start_at_ms": START, "end_at_ms": cutoffs[-1]}
    evidence.write_text(json.dumps(facts))
    incomplete, _ = call_bot(request)
    withheld = incomplete["homepage"][0]["risk"]["sharpe"]
    assert withheld["value"] is None and "strategy_daily_scope_or_window_unproven" in withheld["missing_reasons"]
    assert {r["account"] for r in withheld["physical_accounts"]} == {"lx", "sy"}
    series["physical_accounts"].append({"account": "sy", "broker": "futu"})
    series["scope_evidence_refs"] = ["independent-return-includes-lx-and-sy"]
    evidence.write_text(json.dumps(facts))
    local, observed = call_bot(request)
    assert local == observed
    assert local["homepage"][0]["earnings"] == incomplete["homepage"][0]["earnings"]
    assert local["homepage"][0]["capital_efficiency"] == incomplete["homepage"][0]["capital_efficiency"]
    answer = execute_explicit_control(ControlCommand(TOOL, request),
        request=BotInboundRequest(text="/income 评价", sender_id="synthetic", config_key="us"),
        command_id="test-sharpe", operation_store=None)
    assert "0.787" in answer.response_text and "strategy_twr" in answer.response_text and "n=60" in answer.response_text
    assert "按 252 交易日年化" in answer.response_text
    assert local["homepage"][0]["trade_quality"] == incomplete["homepage"][0]["trade_quality"]
    assert "未平仓影响待核" in answer.response_text and "已完成交易胜率 100.00%（1/1）" in answer.response_text
    server = query_http.create_performance_query_server(config_key="us", config_path=config, token=TOKEN,
                                                         port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        assert call_bot(request)[0] == local
        for row in series["observations"]:
            row["daily_return"] = "0.01"
        evidence.write_text(json.dumps(facts))
        no_variation = call_bot(request)[0]["homepage"][0]["risk"]["sharpe"]
        assert no_variation["value"] is None and no_variation["status"] == "not_applicable"
        assert no_variation["reason_code"] == "zero_excess_return_variance"
        rates.pop(2)
        series["observations"].pop(4)
        evidence.write_text(json.dumps(facts))
        ratio = call_bot(request)[0]["homepage"][0]["risk"]["sharpe"]
        assert ratio["value"] is None and ratio["missing_interval_count"] == 2
        assert ratio["sample_n"] == 58
        assert set(ratio["missing_reasons"]) == {"daily_risk_free_rate_missing", "strategy_daily_return_missing"}
        assert [r["start_at_ms"] for r in ratio["missing_intervals"]] == [cutoffs[2], cutoffs[4]]


def test_outside_observation_does_not_make_single_account_sharpe_appear_on_combined_screen(tmp_path, monkeypatch):
    from test_evaluation_phase1 import DAY
    from test_evaluation_strategy_sharpe import daily_facts

    _, config, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    cutoffs = [START + (n + 2 * (n // 5)) * DAY for n in range(61)]
    first, rates = daily_facts(cutoffs)
    second, _ = daily_facts(cutoffs, account="sy")
    facts = json.loads(evidence.read_text())
    facts["physical_account_bindings"][1]["strategy_exclusion"] = {
        "start_at_ms": START, "end_exclusive_at_ms": cutoffs[-1], "verified": True,
        "no_allocated_funds": True, "evidence_refs": ["outside-mandate"]}
    facts.update(strategy_daily_returns=[first], risk_free_rate_series=rates)
    request = {"basis": "evaluation", "window_kind": "statement", "start_at_ms": START, "end_at_ms": cutoffs[-1]}
    evidence.write_text(json.dumps(facts))
    baseline = call_bot(request)[0]["homepage"][0]
    assert round(float(baseline["risk"]["sharpe"]["value"]), 3) == .787
    second["observations"].append({"start_at_ms": cutoffs[-1], "end_at_ms": cutoffs[-1] + DAY,
                                   "daily_return": "0", "evidence_refs": []})
    facts["strategy_daily_returns"].append(second)
    evidence.write_text(json.dumps(facts))
    args = ["option-performance", "report", "--config-key", "us", "--basis", "evaluation",
            "--window-kind", "statement", "--start-at-ms", str(START), "--end-at-ms", str(cutoffs[-1])]
    result = cli.handle_option_performance_command(parse_args(args + ["--evidence-file", str(evidence)]))
    local, observed = call_bot(request)
    for data in (result, local, observed):
        ratio = data["homepage"][0]["risk"]["sharpe"]
        assert ratio["value"] is None and "strategy_daily_scope_or_window_unproven" in ratio["missing_reasons"]
        assert {r["account"] for r in ratio["physical_accounts"]} == {"lx", "sy"}
    assert all(local["homepage"][0][key] == baseline[key] for key in ("earnings", "capital_efficiency", "trade_quality"))
    server = query_http.create_performance_query_server(config_key="us", config_path=config, token=TOKEN,
                                                         port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        assert cli.handle_option_performance_command(parse_args(args)) == result
        assert call_bot(request) == (local, observed)
        control = execute_explicit_control(ControlCommand(TOOL, request),
            request=BotInboundRequest(text="/income 评价", sender_id="synthetic", config_key="us"),
            command_id="test-unproven-joint-scope", operation_store=None)
        assert control.ok and "strategy_daily_scope_or_window_unproven" in control.response_text
        assert "0.787" not in control.response_text


def test_large_trade_pages_keep_structured_protected_allocations_and_one_total(tmp_path, monkeypatch):
    writer, _, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    writer.upsert_trade_event(option("big", "open", 12, price="1", contracts=25, symbol="BIG"))
    for i in range(25):
        writer.upsert_trade_event(option(f"c{i}", "close", 15, price=".25", symbol="BIG", target="big"))
    request = {**YTD, "eval_view": "trade", "config_key": "us", "eval_symbol": "BIG"}
    control = execute_explicit_control(ControlCommand(TOOL, request),
        request=BotInboundRequest(text="/income 评价 交易 symbol=BIG", sender_id="synthetic", config_key="us"),
        command_id="large-trade", operation_store=None)
    assert control.ok and "BIG CSP" in control.response_text and "+1,875" in control.response_text
    assert "trade · 0/1" not in control.response_text
    totals, contracts, identifiers, first = [], [], set(), None
    payload = dict(request)
    for _ in range(25):
        data, model = call_bot(payload)
        assert "text" not in data and "text" not in model
        assert len(json.dumps(data, ensure_ascii=False).encode()) <= 5000
        assert len(json.dumps(model, ensure_ascii=False).encode()) <= 6000
        assert data["pagination"]["matched_count"] == 1 and data["rows"]
        row, = model["rows"]
        part = model["row_page"]
        assert part["field"] == "terminals" and part["total"] == 25 and part["offset"] == len(contracts)
        if "value" in row:
            totals.append(val(row, "value"))
            assert part["offset"] == 0 and row["contracts"] == 25
        for item in row["terminals"]:
            assert item["event_id"]
            assert item["closed_at_ms"] == START + 15 * 86400000
            identifiers.add(item["allocation_id"])
            contracts.append(item["contracts"])
        assert part["end_exclusive"] == len(contracts)
        assert data["next_cursor"] == model["next_cursor"]
        if not data["next_cursor"]:
            break
        first = first or model["next_cursor"]
        payload["cursor"] = model["next_cursor"]
    assert first and len(identifiers) == len(contracts) == sum(contracts) == 25 and totals == [1875]
    continued = positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**request, "cursor": first})[0]
    assert continued["row_page"]["offset"] > 0 and "value" not in continued["rows"][0]
    changed = json.loads(evidence.read_text())
    changed["physical_account_bindings"][0]["evidence_refs"] = ["amended"]
    evidence.write_text(json.dumps(changed))
    with pytest.raises(AgentToolError, match="cursor_invalidated"):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**request, "cursor": first})


@pytest.mark.parametrize("fx_count", [0, 23, 51])
def test_intraday_trade_continuations_return_all_fx_times_and_refs(tmp_path, monkeypatch, fx_count):
    from dataclasses import replace
    from test_evaluation_phase1 import DAY

    writer, _, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    writer.upsert_trade_event(option("big", "open", 12, price="1", contracts=50, symbol="BIG"))
    instants = [START + 12 * DAY]
    for i in range(50):
        event = option(f"c{i}", "close", 15, price=".25", symbol="BIG", target="big")
        instants.append(event.event_time_ms + i * 60_000)
        writer.upsert_trade_event(replace(event, event_time_ms=instants[-1]))
    facts = json.loads(evidence.read_text())
    facts["supplemental_fx_rates"] = [{"fact_id": f"synthetic-spot-{index:03}", "base_currency": "USD",
        "quote_currency": "CNY", "rate": "7", "rate_kind": "spot", "effective_at_ms": at, "observed_at_ms": at,
        "source": "broker_book", "source_id": f"fx-{index}", "evidence_refs": ["intraday-fx"]}
        for index, at in enumerate(instants[:fx_count])]
    evidence.write_text(json.dumps(facts))
    payload = {**YTD, "eval_view": "trade", "config_key": "us", "eval_symbol": "BIG"}
    inbound = BotInboundRequest(text="/income 评价 交易 symbol=BIG", sender_id="synthetic", config_key="us")
    totals, terminals, times, refs = [], [], [], []
    collected = {"terminals": terminals, "cny.missing_at_ms": times, "cny.fact_ids": refs}
    for i in range(25):
        data, model = call_bot(payload)
        assert "text" not in data and "text" not in model
        assert len(json.dumps(data, ensure_ascii=False).encode()) <= 5000
        assert len(json.dumps(model, ensure_ascii=False).encode()) <= 6000
        assert data["pagination"]["matched_count"] == 1 and data["next_cursor"] == model["next_cursor"]
        row, = model["rows"]
        part = model["row_page"]
        records = collected[part["field"]]
        assert part["offset"] == len(records)
        if part["offset"] == 0:
            control = execute_explicit_control(ControlCommand(TOOL, payload), request=inbound,
                command_id=f"large-intraday-{i}", operation_store=None)
            assert control.ok and "BIG CSP" in control.response_text
            assert ("+3,750" in control.response_text) == (i == 0)
        if "value" in row:
            assert i == 0 and row["contracts"] == 50
            totals.append(val(row, "value"))
            assert (val(row, "cny") == 26250 if fx_count == 51 else row["cny"]["value"] is None)
        terminals.extend(row.get("terminals", []))
        times.extend(row.get("cny", {}).get("missing_at_ms", []))
        refs.extend(row.get("cny", {}).get("fact_ids", []))
        assert part["end_exclusive"] == len(records) <= part["total"]
        if not data["next_cursor"]:
            break
        payload["cursor"] = model["next_cursor"]
    assert not data["next_cursor"] and totals == [3750]
    assert len(terminals) == len({t["allocation_id"] for t in terminals}) == 50
    assert all(t["event_id"] and t["contracts"] == 1 for t in terminals)
    assert sorted(t["closed_at_ms"] for t in terminals) == instants[1:]
    assert times == instants[fx_count:]
    assert refs == [f"synthetic-spot-{i:03}" for i in range(fx_count)]


@pytest.mark.parametrize(("contracts", "converted"), [(1, 2), (50, 1), (50, 23), (50, 51)])
def test_bot_observed_cash_conversions_never_echo_raw_close_ids(tmp_path, monkeypatch, contracts, converted):
    from dataclasses import replace
    from datetime import datetime, timezone

    from src.application.cash_conversion import attach_trade_event_cash_conversions

    writer, _, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    refs = set()
    events = [option("big", "open", 12, price="1", contracts=contracts, symbol="BIG")]
    for i in range(contracts):
        event = option(f"synthetic-close-{i:03}", "close", 15, price=".25", symbol="BIG", target="big")
        events.append(replace(event, event_time_ms=event.event_time_ms + i * 60_000))
    for index, event in enumerate(events):
        if (index == 1 if converted == 1 else index < converted):
            instant = datetime.fromtimestamp(event.event_time_ms / 1000, timezone.utc)
            event = attach_trade_event_cash_conversions(event, fx_payload={
                "rates": {"USDCNY": 7}, "timestamp": instant.isoformat()}, observed_at_ms=event.event_time_ms + 1)
            conversion = event.raw_payload["cash_conversions"]["option_trade_cash_gross"]
            assert conversion["status"] == "observed"
            refs.add(conversion["conversion_id"])
        writer.upsert_trade_event(event)
    request = {**YTD, "eval_view": "trade", "config_key": "us", "eval_symbol": "BIG"}
    collected, allocations, values = [], [], []
    for _ in range(30):
        data, model = call_bot(request)
        assert "option_trade_cash_gross:" not in json.dumps(model)
        assert len(json.dumps(data, ensure_ascii=False).encode()) <= 5000
        assert len(json.dumps(model, ensure_ascii=False).encode()) <= 6000
        row, = model["rows"]
        if "value" in row:
            values.append(val(row, "value"))
            if converted == contracts + 1:
                assert val(row, "cny") == contracts * 75 * 7
            else:
                assert row["cny"]["value"] is None
        collected.extend(row.get("cny", {}).get("fact_ids", []))
        for terminal in row.get("terminals", []):
            assert terminal["event_id"]
            allocations.append(terminal["allocation_id"])
        if not model["next_cursor"]:
            break
        request["cursor"] = model["next_cursor"]
    assert not model["next_cursor"] and values == [contracts * 75]
    assert collected == sorted(refs) and len(set(allocations)) == len(allocations) == contracts


@pytest.mark.parametrize("view", ["trade", "gaps"])
def test_bot_suppresses_unverified_stock_quantity_across_related_rows(tmp_path, monkeypatch, view):
    from test_evaluation_inventory_proof import direct_sale, entitlement

    writer, _, evidence = bound(tmp_path, monkeypatch, mixed=True)
    writer.upsert_assigned_stock_event(direct_sale(target_stock_lot_id="missing"))
    facts = json.loads(evidence.read_text())
    facts["corporate_actions_and_income"].append(entitlement(29))
    evidence.write_text(json.dumps(facts))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    request = {**YTD, "eval_view": view, "eval_strategy": "csp", "eval_symbol": "SYNTH"}
    found = set()
    for _ in range(10):
        data, model = call_bot(request)
        for row in model["rows"]:
            if row["source_kind"] in {"stock", "dividend"}:
                assert row["shares_opened"] == 100 and row.get("shares_remaining") is None
                found.add(row["source_kind"])
        if not data["next_cursor"]:
            break
        request["cursor"] = data["next_cursor"]
    assert found == {"stock", "dividend"}


def test_model_keeps_consistent_batch_links_without_revealing_event_aliases(tmp_path, monkeypatch):
    from test_evaluation_inventory_proof import direct_sale, settlement
    from domain.domain.assigned_stock import assigned_stock_lot_id_for_event

    writer, _, evidence = bound(tmp_path, monkeypatch, mixed=True)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    opened, assigned, sale = "synthetic-open-7", "synthetic-assignment-7", "synthetic-sale-7"
    batch = assigned_stock_lot_id_for_event(assigned)
    writer.upsert_trade_event(option(opened, "open", 6, symbol="PART", price="1"))
    writer.upsert_trade_event(option(assigned, "assignment", 15, symbol="PART", target=opened, settlement=settlement("buy")))
    writer.upsert_assigned_stock_event(direct_sale(symbol="PART", stock_event_id=sale, target_stock_lot_id=batch))
    seen = {}
    for view in ("trade", "cycle"):
        request = {**YTD, "eval_view": view, "eval_symbol": "PART"}
        rows = []
        for _ in range(10):
            raw, model = call_bot(request)
            assert len(raw["rows"]) == len(model["rows"])
            rows.extend(model["rows"])
            if not model["next_cursor"]:
                break
            request["cursor"] = model["next_cursor"]
        seen[view] = rows
    stock, = [row for row in seen["trade"] if row["source_kind"] == "stock"]
    dividend, = [row for row in seen["trade"] if row["source_kind"] == "dividend"]
    cycle, = seen["cycle"]
    assert stock["stock_lot_id"] == dividend["stock_lot_id"] == cycle["stock_lot_ids"][0]
    assert stock["open_event_id"] == cycle["open_event_id"]
    assert stock["source_assignment_event_id"] == cycle["terminal_event_id"]
    assert stock["sales"][0]["shares"] == 100 and stock["sales"][0]["stock_event_id"] == sale


def test_local_control_income_supports_hk_and_us_config_paths_and_rejects_mismatch(tmp_path, monkeypatch):
    from src.application.config_yaml import build_yaml_runtime_config_file
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    root = Path(__file__).resolve().parents[1]
    src_yaml = root / "configs" / "examples" / "config.yaml.example"
    hk_cfg = tmp_path / "config.hk.json"
    us_cfg = tmp_path / "config.us.json"
    build_yaml_runtime_config_file(repo_root=root, market="hk", config_path=src_yaml, output_config_path=hk_cfg)
    build_yaml_runtime_config_file(repo_root=root, market="us", config_path=src_yaml, output_config_path=us_cfg)
    custom_hk = tmp_path / "custom_hk_runtime.json"
    custom_hk.write_text(hk_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    db = tmp_path / "output_shared" / "state" / "option_positions.sqlite3"
    db.parent.mkdir(parents=True, exist_ok=True)
    SQLiteOptionPositionsRepository(db)

    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.delenv("OM_PERFORMANCE_SERVICE_URL", raising=False)
    monkeypatch.delenv("OM_PERFORMANCE_EVIDENCE_FILE", raising=False)

    for cmd_text in ("/income", "/income 评价"):
        cmd = parse_bot_control_command(cmd_text)
        for cfg_path, cfg_key, expected_market in (
            (str(hk_cfg), None, "hk"),
            (str(hk_cfg), "hk", "hk"),
            (str(hk_cfg), " HK ", "hk"),
            (str(custom_hk), None, "hk"),
            (str(us_cfg), None, "us"),
        ):
            req = BotInboundRequest(text=cmd_text, sender_id="synthetic", config_path=cfg_path, config_key=cfg_key)
            res = execute_explicit_control(cmd, request=req, command_id="local-scope", operation_store=None)
            assert res.ok, (cmd_text, cfg_path, cfg_key, res.error)
            assert res.result["data"]["scope"]["config_key"] == expected_market

    # Direct tool calls: HK config_path without config_key works; omitting both still defaults to US.
    direct_hk = execute_tool(TOOL, {"config_path": str(hk_cfg), "period": "mtd"})
    assert direct_hk["ok"] and direct_hk["data"]["scope"]["config_key"] == "hk"
    direct_default = execute_tool(TOOL, {"period": "mtd"})
    assert direct_default["ok"] and direct_default["data"]["scope"]["config_key"] == "us"

    # Negative: explicit config_key conflicting with standard filename fails closed with SCOPE_ERROR (zero tool call).
    for cfg_path, bad_key in ((str(hk_cfg), "us"), (str(us_cfg), "hk")):
        req = BotInboundRequest(text="/income", sender_id="synthetic", config_path=cfg_path, config_key=bad_key)
        with pytest.raises(AgentToolError) as caught:
            execute_explicit_control(
                parse_bot_control_command("/income"),
                request=req,
                command_id="scope-mismatch",
                operation_store=None,
                execute_tool_fn=lambda *a, **kw: pytest.fail("conflicting scope must not execute tool"),
            )
        assert caught.value.code == "SCOPE_ERROR"

    # Negative: custom filename with conflicting explicit config_key fails closed via load_runtime_config.
    bad_custom = execute_explicit_control(
        parse_bot_control_command("/income"),
        request=BotInboundRequest(text="/income", sender_id="synthetic", config_path=str(custom_hk), config_key="us"),
        command_id="custom-mismatch",
        operation_store=None,
    )
    assert not bad_custom.ok and bad_custom.error["code"] == "READ_ERROR"

    # Input defense: non-string or blank config_path in normalize_option_performance_request.
    for raw_path in (123, "   ", None):
        norm, _ = query.normalize_option_performance_request(
            {"config_path": raw_path, "period": "mtd"}, normalize_broker=positions.normalize_broker
        )
        assert norm["config_key"] == "us"
    with pytest.raises(PerformanceQueryError):
        query.normalize_option_performance_request(
            {"config_key": "jp", "config_path": str(hk_cfg)}, normalize_broker=positions.normalize_broker
        )


def test_income_evaluation_parser_maps_account_unattributed_other_and_rejects_duplicates(tmp_path, monkeypatch):
    _, _, evidence = bound(tmp_path, monkeypatch)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))

    for text, expected in (
        ("/income 评价 账户", {"period": "ytd", "basis": "evaluation", "eval_view": "account"}),
        ("/income 评价 account", {"period": "ytd", "basis": "evaluation", "eval_view": "account"}),
        ("/income 评价 交易 unattributed", {"period": "ytd", "basis": "evaluation", "eval_view": "trade", "eval_strategy": "unattributed"}),
        ("/income 评价 交易 other", {"period": "ytd", "basis": "evaluation", "eval_view": "trade", "eval_strategy": "other"}),
        ("/income 评价 交易 未归属", {"period": "ytd", "basis": "evaluation", "eval_view": "trade", "eval_strategy": "unattributed"}),
        ("/income 评价 交易 其他", {"period": "ytd", "basis": "evaluation", "eval_view": "trade", "eval_strategy": "other"}),
    ):
        assert parse_bot_control_command(text).arguments == expected

    # Configured account name takes precedence over view/strategy keywords.
    acct_priority = parse_bot_control_command("/income 评价 account", accounts=("account", "lx"))
    assert acct_priority.arguments == {"period": "ytd", "basis": "evaluation", "account": "account"}

    # End-to-end rendering for eval_view=account through Bot Control.
    acct_cmd = parse_bot_control_command("/income 评价 账户")
    acct_res = execute_explicit_control(
        ControlCommand(TOOL, {**acct_cmd.arguments, "as_of_date": YTD["as_of_date"]}),
        request=BotInboundRequest(text="/income 评价 账户", sender_id="synthetic", config_key="us"),
        command_id="eval-account-view",
        operation_store=None,
    )
    assert acct_res.ok and "account ·" in acct_res.response_text

    # Negative: duplicate view / strategy / symbol must raise NEEDS_CLARIFICATION instead of silently overwriting.
    for text, expected_hint in (
        ("/income 评价 策略 交易", "只能选择一个评价视图。"),
        ("/income 评价 交易 明细", "只能选择一个评价视图。"),
        ("/income 评价 账户 account", "只能选择一个评价视图。"),
        ("/income 评价 交易 csp cc", "只能选择一个评价策略。"),
        ("/income 评价 交易 unattributed 未归属", "只能选择一个评价策略。"),
        ("/income 评价 symbol=NVDA symbol=AAPL", "只能指定一个标的。"),
    ):
        with pytest.raises(AgentToolError) as caught:
            parse_bot_control_command(text)
        assert caught.value.code == "NEEDS_CLARIFICATION"
        assert caught.value.hint == expected_hint


@query.option_performance_report_now_ms(END - 1)
@query_cursor.query_cursor_now((END - 1) // 1000)
def test_evaluation_replayable_cursor_survives_real_wall_clock_second_boundary(tmp_path, monkeypatch):
    writer, _, evidence = bound(tmp_path, monkeypatch, mixed=True)
    hk = dict(currency="HKD", expiration="2027-01-29")
    for name, side, kind, symbol in [("sp", "short", "put", "00700"), ("sc", "short", "call", "00941"),
                                     ("lp", "long", "put", "00005"), ("lc", "long", "call", "09988")]:
        writer.upsert_trade_event(option(name, "open", 4, symbol=symbol, side=side, option_type=kind, price="1", **hk))
    writer.upsert_trade_event(option("usd", "open", 2, symbol="AAPL", price="1", strategy=None, expiration="2027-01-29"))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    request = {"basis": "evaluation", "account": "lx", "config_key": "us"}

    t0 = int(time.time())
    first, _ = call_bot(request)
    assert first["next_cursor"]
    while int(time.time()) == t0:
        time.sleep(0.02)
    second = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)[0]
    assert first == second
    assert query_cursor.decode_evidence_cursor(
        first["next_cursor"], query_cursor._key(), now=(END - 1) // 1000,
    )["iat"] == (END - 1) // 1000
