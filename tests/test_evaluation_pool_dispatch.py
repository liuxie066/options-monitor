"""Allocated capital is available through the existing CLI, HTTP and signed query paths."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest

from domain.domain.performance.evaluation_window import EvaluationWindow
from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tools import positions
from src.application.bot.control.command_parser import parse_bot_control_command
from src.application.performance import query, query_http
from src.infrastructure import signed_cursor
from src.infrastructure.option_performance_client import query_option_performance
from src.interfaces.cli import option_performance as cli
from src.interfaces.cli.main import parse_args
from test_evaluation_behavior import position
from test_evaluation_cutoff import NOW, TICK, book, control_screen
from test_evaluation_dispatch import YTD, bound, call_bot
from test_evaluation_dynamic_pool import (
    DAY, END, START, WINDOW, bind, pack, point, statement, StockInstrumentKey, price, option, val,
)
from test_evaluation_paired_branches import paired, exit_leg
from test_evaluation_pool_daily import daily_pool
from test_evaluation_rate_dispatch import control
from test_performance_query_service import TOKEN, _running


def paired_pool(tmp_path, monkeypatch, market="us", automatic=False):
    writer, config, path = bound(tmp_path, monkeypatch, market=market, mixed=True)
    facts = json.loads(path.read_text())
    for family, currency in (("csp_lc", "USD"), ("cc_lp", "HKD")):
        for leg in paired(writer, family, currency=currency, prefix=currency):
            exit_leg(writer, leg)
    period = EvaluationWindow("observation", START - 1, TICK) if automatic else WINDOW
    start, end = period.effective_start_at_ms, period.effective_end_exclusive_at_ms
    def usd(t, c):
        return point(t, c, ("active", "SYNTH", 10, 10))
    facts.update(pack(statement(period, [usd(start, 20000), usd(end, 9254)], monitors={"SYNTH": True}),
                      statement(period, [point(start, 20000), point(end, 18500)], currency="HKD")))
    facts["supplemental_valuation_marks"] = [price(StockInstrumentKey("SYNTH", "USD"), t, v, period=period)
                                              for t, v in ((start, 74), (end, 94))]
    if automatic:
        facts["custody_observations"] = [book(TICK, **bind(), positions=[position(shares=110)]),
                                          book(TICK, **bind("HKD"), positions=[])]
        writer.upsert_trade_event(replace(option("future", "open", 29, symbol="LATER"), event_time_ms=TICK + 1))
    path.write_text(json.dumps(facts))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(path))
    return writer, config, path


def _cli(args):
    return cli.handle_option_performance_command(parse_args(["option-performance", "report", *args]))


def _pages(request, reference):
    first, rows = None, []
    while True:
        agent = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)[0]
        raw, model = call_bot(request)
        assert raw["quality"]["input_digest"] == reference["quality"]["input_digest"]
        assert raw["period"] == reference["period"] and model["period"] == reference["period"]
        for data in (raw, model, agent):
            assert len(json.dumps(data, ensure_ascii=False).encode()) <= 6000
            assert "synthetic-lx" not in json.dumps(data)
        if first is None:
            first = raw
        key = "homepage" if reference["detail"]["view"] == "overview" else "rows"
        assert raw[key] == agent[key] == model[key]
        assert raw[key]
        rows.extend(raw[key])
        if not model.get("next_cursor"):
            return first, rows
        request = dict(request, cursor=model["next_cursor"])


@pytest.mark.parametrize("market", ["hk", "us"])
def test_dynamic_and_paired_results_survive_all_local_and_loopback_paths(tmp_path, monkeypatch, market):
    writer, config, evidence = paired_pool(tmp_path, monkeypatch, market)
    with writer._connect() as c:
        before = list(c.iterdump())
    req = {**YTD, "account": "lx", "config_key": market}
    args = ["--config-key", market, "--account", "lx", "--as-of-date", req["as_of_date"]]
    evaluation = [*args, "--basis", "evaluation"]
    full = _cli([*evaluation, "--evidence-file", str(evidence)])
    breakdown = _cli([*evaluation, "--eval-view", "capital", "--evidence-file", str(evidence)])
    assert full["quality"]["input_digest"] == breakdown["quality"]["input_digest"]
    old = {basis: _cli([*args, "--period", "ytd", "--basis", basis])
           for basis in ("terminated", "cashflow", "opening_cohort")}
    assert _cli([*args, "--period", "ytd"]) == old["terminated"]
    assert parse_bot_control_command("/income lx").arguments.get("period") == "mtd"
    assert parse_bot_control_command("/income lx 评价 资金").arguments["eval_view"] == "capital"

    def check():
        _, homes = _pages(req, full)
        assert len(homes) == 2
        for i, (currency, pnl, principal, votes, current) in enumerate(
                [("HKD", -1500, 20000, 1, 1), ("USD", -1346, 20740, 2, 3)]):
            for h in (homes[i], full["homepage"][i]):
                assert h["currency"] == currency and val(h["earnings"], "net_pnl") == pnl
                assert abs(val(h["capital_efficiency"], "allocated_return") - Decimal(pnl)/principal) < Decimal("1e-9")
                q = h["trade_quality"]
                assert (q["completed_win_rate"]["denominator"], q["current_profit_share"]["denominator"]) == (votes, current)
                assert sorted(val(r, "net_pnl") for g in h["by_group"] for r in g.get("legs", [])) == [-4500, 3000]
        _, detail = _pages(dict(req, eval_view="capital"), breakdown)
        assert [(r["kind"], r["currency"]) for r in detail] == [
            (r["kind"], r["currency"]) for r in breakdown["detail"]["rows"]]
        text = control(market)
        assert "划拨资金收益率 -7.50%" in text and "划拨资金收益率 -6.49%" in text
        assert text.count("已完成交易胜率") == 2 and text.count("当前盈利交易占比") == 2
        assert "净划拨" in control(market, "/income lx 评价 资金")
        for basis, expected in old.items():
            assert _cli([*args, "--period", "ytd", "--basis", basis]) == expected

    check()
    server = query_http.create_performance_query_server(config_key=market, config_path=config,
        token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "not-readable"))
        assert _cli(evaluation) == full
        assert query_option_performance(dict(req, eval_view="capital"), url=url, token=TOKEN)[0] == breakdown
        check()
    with writer._connect() as c:
        assert list(c.iterdump()) == before


def test_dynamic_default_follows_matched_snapshot_and_signed_cutoff(tmp_path, monkeypatch):
    class Clock(datetime):
        tick = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(cls.tick / 1000, tz)

    monkeypatch.setattr(query, "datetime", Clock)
    monkeypatch.setattr(signed_cursor, "time", SimpleNamespace(time=lambda: Clock.tick / 1000))
    _, config, path = paired_pool(tmp_path, monkeypatch, automatic=True)
    req = {"basis": "evaluation", "account": "lx", "config_key": "us"}
    args = ["--basis", "evaluation", "--account", "lx", "--config-key", "us"]
    expected = _cli([*args, "--evidence-file", str(path)])
    period = expected["period"]
    assert period["snapshot_status"] == "matched" and period["valuation_end_at_ms"] == TICK
    assert period["requested_end_at_ms"] == NOW and period["balance_boundary"] == "after_events"
    assert [val(h["earnings"], "net_pnl") for h in expected["homepage"]] == [-1500, -1346]

    def check():
        Clock.tick = NOW
        first, model = call_bot(req)
        cursor = model["next_cursor"]
        assert cursor and model["homepage"][0]["currency"] == "HKD"
        assert val(model["homepage"][0]["capital_efficiency"], "allocated_return") == Decimal("-.075")
        for suffix in ("", " 资金"):
            text = control_screen("us", "/income lx 评价" + suffix).response_text
            assert "2026-01-30 00:00:00.693 北京时间 · 事件后" in text
            assert all(x in text for x in ("划拨资金收益率 -7.50%", "划拨资金收益率 -6.49%"))
        data, _ = call_bot(dict(req, eval_view="capital"))
        assert [(r["currency"], Decimal(r["strategy_pnl"]), Decimal(r["excluded_active_pnl"]))
                for r in data["rows"] if r["kind"] == "allocation"] == [("HKD", -1500, 0), ("USD", -1346, 200)]
        assert all(r["at_ms"] in {START - 1, TICK} for r in data["rows"] if r["kind"] == "balance")
        Clock.tick += 8200
        second, answer = call_bot(dict(req, cursor=cursor))
        for item in (first, model, data, second, answer):
            assert item["period"] == period
            assert item["quality"]["input_digest"] == expected["quality"]["input_digest"]
        assert not answer.get("next_cursor") and answer["homepage"][0]["currency"] == "USD"
        assert val(answer["homepage"][0]["earnings"], "net_pnl") == -1346
        Clock.tick = NOW
        return cursor

    check()
    server = query_http.create_performance_query_server(config_key="us", config_path=config,
                                                         token=TOKEN, port=0, evidence_file=path)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        assert _cli(args) == expected
        cursor = check()
        data = json.loads(path.read_text())
        data["strategy_pool_history"][0]["revision"] = 2
        path.write_text(json.dumps(data))
        with pytest.raises(AgentToolError, match="cursor_invalidated"):
            positions.OPTION_PERFORMANCE_REPORT_TOOL.call(dict(req, cursor=cursor))
        data["strategy_pool_history"][0]["balances"].pop()
        path.write_text(json.dumps(data))
        Clock.tick = NOW
        screen = control_screen("us").response_text
        assert "划拨资金收益率 缺切点余额" in screen and "划拨资金收益率 -7.50%" in screen
        assert "策略净损益 -1,346" in screen and "当前盈利交易占比 100.00%（3/3）" in screen


def test_capital_days_and_sharpe_use_one_signed_origin_through_the_last_page(tmp_path, monkeypatch):
    writer, config, evidence = bound(tmp_path, monkeypatch, market="hk", mixed=True)
    period = EvaluationWindow("statement", START, START + 60 * DAY)
    facts, _ = daily_pool(writer, period, currency="HKD")
    evidence.write_text(json.dumps(facts))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    req = {"basis": "evaluation", "account": "lx", "config_key": "hk", "as_of_date": "2026-03-01"}
    args = ["--config-key", "hk", "--account", "lx", "--as-of-date", req["as_of_date"], "--basis", "evaluation"]
    full = _cli([*args, "--eval-view", "capital", "--evidence-file", str(evidence)])
    home = full["homepage"][0]
    assert home["risk"]["sharpe"]["series_source"] == "derived_strategy_pool"
    assert Decimal(home["risk"]["sharpe"]["value"]).quantize(Decimal(".001")) == Decimal(".787")
    assert val(home["earnings"], "net_pnl") == 360
    assert home["risk"]["sharpe"]["sample_n"] == 60
    rate = val(home["capital_efficiency"], "allocated_return")
    assert (100 * rate).quantize(Decimal(".01")) == Decimal("3.35")
    first, _ = call_bot(req)
    assert first["quality"]["input_digest"] == full["quality"]["input_digest"]
    assert Decimal(first["homepage"][0]["risk"]["sharpe"]["value"]).quantize(Decimal(".001")) == Decimal(".787")
    detail = dict(req, eval_view="capital")
    server = query_http.create_performance_query_server(config_key="hk", config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        assert _cli([*args, "--eval-view", "capital"]) == full
        initial, rows = _pages(detail, full)
        assert initial["next_cursor"]
        screen = control("hk", as_of_date=req["as_of_date"])
        assert "策略夏普 0.787 · 按划拨日收益" in screen and "划拨资金收益率 3.35%" in screen
        top = control("hk", "/income lx 评价 资金", as_of_date=req["as_of_date"])
        assert "1 户 · 期初 10,000" in top and "可核日数 60" in top
        more = control("hk", "/income lx 评价 资金", as_of_date=req["as_of_date"], cursor=initial["next_cursor"])
        assert "分段收益率" in more and top != more
        assert len(rows) == len(full["detail"]["rows"])
        assert [r for r in rows if r["kind"] == "day"] == [r for r in full["detail"]["rows"] if r["kind"] == "day"]
        assert [Decimal(r["daily_return"]) for r in rows if r["kind"] == "day"] == [Decimal(".0106"), Decimal("-.0094")]*30
        assert [Decimal(r["principal"]) for r in rows if r["kind"] == "segment"] == [10000]*60
        assert sum(Decimal(r["net_flow"]) for r in rows if r["kind"] == "movement") == -454
        assert rows[-1]["currency"] == "USD" and rows[-1]["allocated_return"]["value"] is None


def test_model_capital_cursor_with_provider_like_signature_can_continue(tmp_path, monkeypatch):
    from src.application import query_cursor
    from src.application.bot import tools

    writer, _, evidence = bound(tmp_path, monkeypatch, market="hk", mixed=True)
    period = EvaluationWindow("statement", START, START + 60 * DAY)
    facts, _ = daily_pool(writer, period, currency="HKD")
    evidence.write_text(json.dumps(facts))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    # This synthetic key and clock make the real fixture's signature start with
    # om_: an opaque continuation must not be mistaken for a provider identifier.
    monkeypatch.setattr(query_cursor, "_key", lambda: "synthetic-redaction-cursor-74884")
    monkeypatch.setattr(signed_cursor, "time", SimpleNamespace(time=lambda: 1_800_000_000))
    request = {"basis": "evaluation", "account": "lx", "config_key": "hk",
               "as_of_date": "2026-03-01", "eval_view": "capital"}

    def read(cursor=None):
        supplied = request if cursor is None else {**request, "cursor": cursor}
        payload, error = tools.build_tool_payload("option_performance_report", supplied)
        assert error is None
        return tools.call_read_tool("option_performance_report", payload,
                                    allowed_tools=("option_performance_report",))

    first = read()
    assert first["ok"], first.get("error")
    cursor = first["data"]["next_cursor"]
    assert cursor.rsplit(".", 1)[1].startswith("om_")
    original_next = read(cursor)
    assert original_next["ok"], original_next.get("error")
    assert len(original_next["data"]["rows"]) == 14

    observed = tools.model_observation("option_performance_report", first)
    assert observed["ok"], observed.get("error")
    projected_next = read(observed["data"]["next_cursor"])
    assert projected_next["ok"], projected_next.get("error")
    assert observed["data"]["next_cursor"] == cursor
    assert projected_next["data"] == original_next["data"]


def test_bad_usd_allocation_keeps_both_currencies_and_strategy_amounts(tmp_path, monkeypatch):
    from test_evaluation_phase1 import BATCH
    _, _, path = paired_pool(tmp_path, monkeypatch)
    facts = json.loads(path.read_text())
    facts["stock_inventory_baselines"] = [{**bind(), "symbol": "SYNTH", "at_ms": END, "total_shares": 110,
        "can_sell_qty": 110, "can_sell_excludes_locked": False, "cc_allocations": [None],
        "lots": [{"stock_lot_id": "active", "shares": 10}, {"stock_lot_id": BATCH, "shares": 100}]}]
    path.write_text(json.dumps(facts))
    request = {**YTD, "config_key": "us", "account": "lx"}
    args = ["--basis", "evaluation", "--account", "lx", "--config-key", "us", "--as-of-date", YTD["as_of_date"],
            "--evidence-file", str(path)]
    full = _cli(args)
    assert [(r["currency"], val(r["earnings"], "net_pnl")) for r in full["homepage"]] == [("HKD", -1500), ("USD", -1346)]
    _, homes = _pages(request, full)
    assert [(r["currency"], val(r["earnings"], "net_pnl")) for r in homes] == [("HKD", -1500), ("USD", -1346)]
