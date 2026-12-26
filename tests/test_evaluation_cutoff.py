"""The default evaluation must choose a book once, before it counts any activity."""
from dataclasses import replace
from datetime import datetime
import json
from types import SimpleNamespace

import pytest

from domain.domain.assigned_stock import assigned_stock_lot_id_for_event
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import OptionInstrumentKey
from domain.domain.performance.period import normalize_performance_period
from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tools import positions
from src.application.bot.control.command_parser import parse_bot_control_command
from src.application.bot.control.contracts import BotInboundRequest, ControlCommand
from src.application.bot.control.inbound_control import execute_explicit_control
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.performance import query, query_http
from src.infrastructure import signed_cursor
from src.infrastructure.option_performance_client import query_option_performance
from src.interfaces.cli import option_performance as cli
from src.interfaces.cli.main import parse_args
from test_evaluation_behavior import BOOK, position, snapshot, two_batches
from test_evaluation_dispatch import TOOL, bound, call_bot
from test_evaluation_inventory_proof import direct_sale, spot
from test_evaluation_phase1 import BATCH, DAY, END, START, example, option, report, val
from test_performance_query_service import TOKEN, _running

NOW = END - 1
TICK = END - DAY + 693
ROLLING = normalize_performance_period({"period": "ytd"}, report_now_ms=NOW)
HK = {**BOOK, "currency": "HKD"}


def book(at=TICK, **kw):
    return snapshot(**{"observed_at_ms": at, "balance_boundary": "after_events",
                       "snapshot_id": f"stock-{at}", **kw})


def current(writer, facts, period=ROLLING, **kw):
    return report(writer, facts, account="lx", broker="futu", period=period, **kw)


def behavior(data):
    return next(h["behavior"] for h in data["homepage"] if h["currency"] == "USD")


@pytest.mark.parametrize(("after", "expected"), [(True, 758), (False, 240)])
def test_one_instant_for_option_stock_sale_and_remaining_shares(tmp_path, after, expected):
    writer, facts = two_batches(tmp_path)
    start = option("call", "open", 12, option_type="call", strike="100", price="1")
    writer.upsert_trade_event(start)
    writer.upsert_trade_event(replace(option("end", "close", 28, option_type="call", strike="100",
                                              price=".4", target="call"), event_time_ms=TICK))
    writer.upsert_trade_event(replace(option("later", "open", 29, price="10"), event_time_ms=TICK + 1))
    writer.upsert_assigned_stock_event(direct_sale(target_stock_lot_id=BATCH, trade_time_ms=TICK,
        fees="2", fee_provenance={"basis": "actual", "amount": "2", "source": "synthetic"}))
    writer.upsert_assigned_stock_event(direct_sale(stock_event_id="later-sale", trade_time_ms=TICK + 1,
        target_stock_lot_id=assigned_stock_lot_id_for_event("assignment2"), price="140"))
    side = "after_events" if after else "before_events"
    facts["custody_observations"] = [book(TICK - 5, positions=[position(price=120)]),
        book(balance_boundary=side), book(NOW + 1, positions=[position(price=160)]),
        book(TICK + 2, kind="cash", free_cash="500"), book(TICK + 3, physical_account_ref="other")]
    key = OptionInstrumentKey.from_contract_key(start.contract_key, currency="USD", multiplier=100)
    facts["supplemental_valuation_marks"] = [
        {**BOOK, "fact_id": f"call-{at}", "instrument_key": key.instrument_key, "price_basis": "broker_book",
         "balance_boundary": side, "price": px, "effective_at_ms": at} for at, px in [(TICK, ".6"), (TICK + 1, "8")]]
    result = current(writer, facts, eval_view="trade")
    period = result["period"]
    assert period["snapshot_status"] == "matched" and period["requested_end_at_ms"] == NOW
    assert period["valuation_end_at_ms"] == TICK and period["balance_boundary"] == side
    assert period["effective_end_exclusive_at_ms"] == TICK + int(after)
    assert period["effective_start_at_ms"] == START and period["valuation_open_at_ms"] == START - int(after)
    manual = EvaluationWindow("observation" if after else "statement", START - int(after), TICK)
    fixed = current(writer, facts, period=manual, eval_view="trade")
    assert all(result[k] == fixed[k] for k in ("accounting", "homepage", "quality", "analysis", "detail"))
    summary = behavior(result)
    assert val(summary, "known_subtotal") == expected and summary["net_pnl"]["value"] is None
    assert summary["missing_sources"] == 2 and summary["lots"] == 2
    assert val(summary["components"]["option"], "net_pnl") == (460 if after else 440)
    assert val(summary["components"]["stock"], "net_pnl") == (298 if after else -200)
    stock = result["accounting"]["contributions"]["assigned_stock"]
    assert len(stock["sales"]) == int(after) and sum(r["shares_remaining"] for r in stock["lots"]) == (100 if after else 200)
    assert sum(val(r, "period_realized_pnl") for r in stock["lots"]) == (398 if after else 0)
    assert {r["open_event_id"] for r in result["detail"]["rows"]} == {"put", "call"}


@pytest.mark.parametrize(("when", "side", "matched"), [
    (START - 1, "after_events", False), (START, "before_events", False),
    (START, "after_events", True), (START + 1, "before_events", True),
    (NOW, "after_events", True), (NOW + 1, "after_events", False), (NOW + 1, "before_events", False),
])
def test_first_and_last_requested_millisecond(tmp_path, when, side, matched):
    writer = SQLiteOptionPositionsRepository(tmp_path / "window.sqlite3")
    writer.upsert_trade_event(option("first", "open", 0, price="1"))
    writer.upsert_trade_event(replace(option("next", "open", 0, symbol="OTHER"), event_time_ms=START + 1))
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [BOOK],
             "custody_observations": [book(when, positions=[], balance_boundary=side)]}
    result = current(writer, facts)
    assert result["period"]["snapshot_status"] == ("matched" if matched else "unavailable")
    if matched:
        assert result["period"]["valuation_end_at_ms"] == when
    assert behavior(result)["lots"] == (1 if matched and when <= START + 1 else 2)


@pytest.mark.parametrize("bad", [
    {"account": "sy"}, {"broker": "other"}, {"currency": "HKD"}, {"environment": "SIMULATE"},
    {"source": "quotes"}, {"physical_account_ref": "foreign"}, {"complete": False}, {"evidence_refs": []},
    {"positions": [{}]}, {"positions": [position(), position()]}, {"positions": [position(shares=3.5)]},
    {"positions": [position(shares=-1)]}, {"positions": [{**position(), "currency": "HKD"}]},
    {"kind": "cash"}, {"revision": True}, {"revision": 0}, {"observed_at_ms": NOW + 1},
    {"observed_at_ms": NOW + 1, "balance_boundary": "before_events"},
])
def test_no_reliable_snapshot_preserves_only_known_items(tmp_path, bad):
    writer, facts = two_batches(tmp_path)
    facts["custody_observations"] = [book(**bad)]
    result = current(writer, facts)
    assert result["period"]["snapshot_status"] == "unavailable"
    assert result["period"]["effective_end_exclusive_at_ms"] == END
    value = behavior(result)
    assert val(value, "known_subtotal") == 400 and value["missing_sources"] == 4
    assert value["net_pnl"]["value"] is None


def test_book_revision_and_missing_prices_do_not_select_for_profit(tmp_path):
    writer, facts = two_batches(tmp_path)
    books = facts["custody_observations"] = [book(TICK - 1), book(positions=[position(price=130)])]
    books.append(book(revision=2, positions=[{"symbol": "SYNTH", "position_side": "long", "total_shares": 250}]))
    result = current(writer, facts)
    assert result["period"]["valuation_end_at_ms"] == TICK
    assert val(behavior(result), "known_subtotal") == 400
    books.append(book(revision=2, positions=[position(price=120)]))
    for _ in range(2):
        result = current(writer, facts)
        assert result["period"]["valuation_end_at_ms"] == TICK - 1
        assert val(behavior(result), "known_subtotal") == 200
        books.reverse()
    books.append(book(revision=3, positions=[]))
    assert current(writer, facts)["period"]["valuation_end_at_ms"] == TICK
    books.append(book(revision=4, account="lx", physical_account_ref="foreign"))
    assert current(writer, facts)["period"]["valuation_end_at_ms"] == TICK - 1


def test_common_time_across_accounts_and_currencies_or_no_snapshot(tmp_path):
    writer, facts = two_batches(tmp_path)
    writer.upsert_trade_event(option("hk", "open", 12, symbol="00700", price="1", currency="HKD"))
    facts["custody_observations"] = [book()]
    assert current(writer, facts)["period"]["snapshot_status"] == "unavailable"
    other = {**BOOK, "account": "sy", "physical_account_ref": "another"}
    facts["physical_account_bindings"] += [other, HK]
    books = facts["custody_observations"]
    books += [book(TICK, balance_boundary="before_events", currency="HKD"),
              book(TICK + 2, currency="HKD"), book(TICK + 5, **other)]
    assert current(writer, facts)["period"]["snapshot_status"] == "unavailable"
    books += [book(TICK - 3), book(TICK - 3, currency="HKD"), book(TICK - 4), book(TICK - 4, currency="HKD"),
              book(TICK - 4, **other)]
    assert current(writer, facts, eval_view="trade", eval_symbol="SYNTH")["period"]["valuation_end_at_ms"] == TICK - 3
    assert report(writer, facts, period=ROLLING)["period"]["valuation_end_at_ms"] == TICK - 4
    facts["physical_account_bindings"].append({**BOOK, "account": "other"})
    assert current(writer, facts)["period"]["snapshot_status"] == "unavailable"


@pytest.mark.parametrize("choice", [{"period": "ytd", "as_of_date": "2026-01-30"},
                                     {"period": "month", "month": "2026-01"},
                                     {"period": "year", "year": 2026}, {"period": "mtd", "as_of_date": "2026-01-29"}])
def test_explicit_dates_keep_their_original_window(tmp_path, choice):
    writer, facts = two_batches(tmp_path)
    facts["custody_observations"] = [book()]
    requested = normalize_performance_period(choice, report_now_ms=NOW)
    for fixed in (requested, normalize_performance_period({"period": "ytd"}, report_now_ms=NOW,
                                                          cutoff_ms_override=NOW - 1),
                  EvaluationWindow("statement", START, END), EvaluationWindow("observation", START, NOW)):
        data = current(writer, facts, fixed)
        assert "snapshot_status" not in data["period"]
        assert data["period"]["valuation_end_at_ms"] == fixed.effective_end_exclusive_at_ms
        assert val(behavior(data), "known_subtotal") == 400


@pytest.mark.parametrize("at", [END, float(END)])
def test_no_snapshot_cannot_price_open_options_with_next_tick(tmp_path, at):
    writer = SQLiteOptionPositionsRepository(tmp_path / "future.sqlite3")
    opened = option("put", "open", 1, price="2")
    writer.upsert_trade_event(opened)
    key = OptionInstrumentKey.from_contract_key(opened.contract_key, currency="USD", multiplier=100)
    facts = {"schema_version": "performance_evaluation_evidence.v1", "physical_account_bindings": [BOOK],
             "supplemental_valuation_marks": [{**BOOK, "fact_id": "next", "instrument_key": key.instrument_key,
                 "price_basis": "broker_book", "effective_at_ms": at, "price": "1"}]}
    value = behavior(current(writer, facts))
    assert value["known_subtotal"]["value"] is value["net_pnl"]["value"] is None
    assert val(behavior(current(writer, facts, EvaluationWindow("statement", START, END))), "net_pnl") == 100


def test_future_stock_revision_does_not_restore_superseded_price(tmp_path):
    writer, facts = example(tmp_path, mixed=True, capital=False)
    facts["physical_account_bindings"] = [BOOK]
    marks = facts["supplemental_valuation_marks"]
    previous = next(m for m in marks if m["effective_at_ms"] == END)
    previous.update(effective_at_ms=NOW - 50, valid_until_ms=END + DAY, price=96)
    assert val(behavior(current(writer, facts)), "net_pnl") == 354
    marks.append({**previous, "fact_id": "revision", "supersedes_fact_id": previous["fact_id"],
                  "effective_at_ms": float(END), "price": 94})
    result = behavior(current(writer, facts))
    assert val(result, "known_subtotal") == 254 and result["missing_sources"] == 1
    assert result["net_pnl"]["value"] is None
    assert val(behavior(current(writer, facts, EvaluationWindow("statement", START, END))), "net_pnl") == 154


def test_no_snapshot_ignores_future_fx_without_losing_native_or_trade_conversions(tmp_path):
    writer, facts = example(tmp_path, mixed=True, capital=False)
    facts["physical_account_bindings"] = [BOOK]
    for mark in facts["supplemental_valuation_marks"]:
        if mark["effective_at_ms"] == END:
            mark.update(effective_at_ms=NOW - 50, valid_until_ms=END + DAY)
    rates = facts["supplemental_fx_rates"] = [spot(START + day * DAY, 7, f"prior-{day}") for day in (10, 20, 21, 28)]
    rates.extend([spot(NOW, "7.2", "earlier"), spot(END, "7.1", "future")])
    data = current(writer, facts, eval_view="trade")
    income = data["homepage"][0]["earnings"]
    assert val(income, "net_pnl") == 154 and income["net_pnl_cny"]["value"] is None
    rows = data["detail"]["rows"]
    stock = next(r["cny"] for r in rows if r["source_kind"] == "stock")
    assert stock["missing_at_ms"] == [END] and stock["fact_ids"] == ["prior-20"]
    assert sum(val(r, "cny") for r in rows if r["source_kind"] == "option") == 254 * 7
    explicit = current(writer, facts, EvaluationWindow("statement", START, END))
    assert val(explicit["homepage"][0]["earnings"], "net_pnl_cny") == 2018


def setup_dispatch(tmp_path, monkeypatch, market, *, matched=True):
    writer, config, evidence = bound(tmp_path, monkeypatch, market=market, mixed=True, capital=False)
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    data = json.loads(evidence.read_text())
    data["physical_account_bindings"] = [BOOK, HK]
    data["supplemental_valuation_marks"] = []
    data["custody_observations"] = [book(NOW + 1, balance_boundary="before_events", positions=[position(price=130)]),
                                     book(NOW + 10), book(NOW + 10, currency="HKD", positions=[])]
    if matched:
        data["custody_observations"].extend([book(), book(currency="HKD", positions=[])])
    evidence.write_text(json.dumps(data))
    for currency, symbol in (("USD", "SAFE"), ("HKD", "00700")):
        for side in ("long", "short"):
            for kind in ("put", "call"):
                writer.upsert_trade_event(option(currency + side + kind, "open", 4, currency=currency, symbol=symbol,
                    price="1", side=side, option_type=kind, strategy=None))
    writer.upsert_trade_event(replace(option("later", "open", 29, symbol="LATER"), event_time_ms=TICK + 1))

    class Clock(datetime):
        tick = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(cls.tick / 1000, tz)

    monkeypatch.setattr(query, "datetime", Clock)
    # Two equivalent requests can otherwise be signed on different wall-clock seconds.
    monkeypatch.setattr(signed_cursor, "time", SimpleNamespace(time=lambda: Clock.tick / 1000))
    return writer, config, evidence, Clock


def control_screen(market, label="/income lx 评价"):
    command = ControlCommand(TOOL, parse_bot_control_command(label).arguments)
    result = execute_explicit_control(command,
        request=BotInboundRequest(text=label, sender_id="synthetic", config_key=market),
        command_id="automatic-cutoff", operation_store=None)
    assert result.ok
    return result


@pytest.mark.parametrize(("market", "matched"), [("us", True), ("hk", True), ("hk", False)])
def test_default_cutoff_through_cli_http_agent_bot_and_cursor(tmp_path, monkeypatch, market, matched):
    writer, config, evidence, clock = setup_dispatch(tmp_path, monkeypatch, market, matched=matched)
    args = ["option-performance", "report", "--config-key", market, "--basis", "evaluation", "--account", "lx"]
    payload = {"basis": "evaluation", "config_key": market, "account": "lx"}
    with writer._connect() as conn:
        before = list(conn.iterdump())
    local = cli.handle_option_performance_command(parse_args([*args, "--evidence-file", str(evidence)]))
    period, digest = local["period"], local["quality"]["input_digest"]
    assert period["kind"] == "ytd" and period["requested_end_at_ms"] == NOW
    assert period["snapshot_status"] == ("matched" if matched else "unavailable")
    assert period["valuation_end_at_ms"] == (TICK if matched else END)
    assert val(behavior(local), "known_subtotal") == (154 if matched else 254)
    assert behavior(local)["lots"] == (6 if matched else 7) and behavior(local)["net_pnl"]["value"] is None
    message = ("持仓估值截至 2026-01-30 00:00:00.693 北京时间 · 事件后" if matched else "缺少可靠的共同持仓快照")

    def verify():
        clock.tick = NOW
        first, visible = call_bot(payload)
        assert first == positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0]
        assert first["period"] == visible["period"] == period
        assert first["next_cursor"] and first["next_cursor"] == visible["next_cursor"]
        assert first["quality"]["input_digest"] == digest
        assert len(json.dumps(first, ensure_ascii=False).encode()) <= 6000
        screen = control_screen(market)
        assert not screen.result["data"]["next_cursor"] and message in screen.response_text
        assert all(t in screen.response_text for t in ("已知小计", "缺项", "USD", "HKD"))
        details = control_screen(market, "/income lx 评价 交易")
        assert message in details.response_text and details.result["data"]["period"] == period
        cursor = first["next_cursor"]
        clock.tick += 5000
        second, model = call_bot({**payload, "cursor": cursor})
        assert second["period"] == model["period"] == period and second["quality"]["input_digest"] == digest
        assert not second["next_cursor"] and [h["currency"] for h in first["homepage"] + second["homepage"]] == ["HKD", "USD"]
        assert val(behavior(second), "known_subtotal") == (154 if matched else 254)
        assert call_bot(payload)[0]["period"]["valuation_end_at_ms"] == NOW + 10
        assert "fixture-account" not in json.dumps(visible)
        clock.tick = NOW
        return cursor

    verify()
    server = query_http.create_performance_query_server(config_key=market, config_path=config,
                                                         token=TOKEN, port=0, evidence_file=evidence)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "must-not-open"))
        assert query_option_performance(payload, url=url, token=TOKEN)[0] == local
        assert cli.handle_option_performance_command(parse_args(args)) == local
        cursor = verify()
        exact = query_option_performance({**payload, "window_kind": "statement", "start_at_ms": START,
                                          "end_at_ms": END}, url=url, token=TOKEN)[0]
        assert "snapshot_status" not in exact["period"] and val(behavior(exact), "known_subtotal") == 3754
        explicit = query_option_performance({**payload, "as_of_date": "2026-01-30"}, url=url, token=TOKEN)[0]
        assert "snapshot_status" not in explicit["period"] and explicit["homepage"] == exact["homepage"]
        legacy = query_option_performance({**payload, "basis": "terminated", "period": "ytd"}, url=url, token=TOKEN)[0]
        assert legacy["terminated_option_net_income"]["by_currency"]["USD"]["amount"] == 254
        assert control_screen(market, "/income lx").result["data"]["period"]["kind"] == "mtd"
        with pytest.raises(query.PerformanceQueryError, match="replay"):
            query_option_performance(payload, url=url, token=TOKEN, replay_at_ms=99999999999999)
        data = json.loads(evidence.read_text())
        data["custody_observations"].append(book(TICK + 1))
        evidence.write_text(json.dumps(data))
        with pytest.raises(AgentToolError, match="cursor_invalidated"):
            positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**payload, "cursor": cursor})
    with writer._connect() as conn:
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize("flag", ["withdrawn", "revoked"])
def test_withdrawn_or_revoked_custody_cannot_trigger_automatic_cutoff(tmp_path, flag):
    writer, facts = two_batches(tmp_path)
    facts["custody_observations"] = [book(TICK, **{flag: True})]
    assert current(writer, facts, period=ROLLING)["period"]["snapshot_status"] == "unavailable"

    # Higher-revision tombstone shields earlier revision.
    facts["custody_observations"] = [book(TICK, revision=1), book(TICK, revision=2, **{flag: True})]
    assert current(writer, facts, period=ROLLING)["period"]["snapshot_status"] == "unavailable"

    # Same-revision valid + minimal withdrawal blocks overlapping book at TICK.
    minimal = {"account": "lx", "broker": "futu", "currency": "USD", "kind": "stock",
               "snapshot_id": f"stock-{TICK}", "revision": 2, flag: True}
    facts["custody_observations"] = [
        book(TICK, revision=2), minimal, book(TICK, snapshot_id="sibling"),
    ]
    assert current(writer, facts, period=ROLLING)["period"]["snapshot_status"] == "unavailable"

    # Positive: rev=1 withdrawn superseded by rev=2 valid matches TICK.
    facts["custody_observations"] = [book(TICK, revision=1, **{flag: True}), book(TICK, revision=2)]
    matched = current(writer, facts, period=ROLLING)
    assert matched["period"]["snapshot_status"] == "matched"
    assert matched["period"]["valuation_end_at_ms"] == TICK


def test_explicit_current_window_pagination_preserves_cst_timezone_sharpe_and_gaps(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo
    from src.application import query_cursor
    from test_evaluation_strategy_sharpe import daily_facts

    cst = ZoneInfo("Asia/Shanghai")
    start_ms = int(datetime(2026, 1, 1, 0, 0, 0, tzinfo=cst).timestamp() * 1000)
    day58_ms = int(datetime(2026, 3, 8, 23, 0, 0, tzinfo=cst).timestamp() * 1000)  # 2026-03-08T15:00:00Z
    day59_ms = int(datetime(2026, 3, 9, 1, 0, 0, tzinfo=cst).timestamp() * 1000)  # 2026-03-08T17:00:00Z (same UTC date!)
    day60_ms = int(datetime(2026, 3, 10, 23, 59, 55, tzinfo=cst).timestamp() * 1000)
    anchor_now_ms = day60_ms - 1  # 2026-03-10T23:59:54.999+08:00
    cutoffs = [start_ms, *[day58_ms - (57 - i) * DAY for i in range(58)], day59_ms, day60_ms]

    writer, config, evidence = bound(tmp_path, monkeypatch, market="us", mixed=True, capital=False)
    for i in range(12):
        writer.upsert_trade_event(
            option(f"hk-open-{i}", "open", 4, currency="HKD", symbol=f"HK.0070{i % 5}",
                   price="1", side="short", option_type="put", strategy=None)
        )
    facts = json.loads(evidence.read_text())
    series_usd, rates_usd = daily_facts(cutoffs, account="lx", currency="USD")
    series_usd.pop("calendar_timezone", None)
    facts["physical_account_bindings"] = [b for b in facts["physical_account_bindings"] if b["account"] == "lx"]
    facts["strategy_daily_returns"] = [series_usd]
    facts["risk_free_rate_series"] = rates_usd
    evidence.write_text(json.dumps(facts))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))

    class Clock(datetime):
        tick = anchor_now_ms

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(cls.tick / 1000, tz)

    monkeypatch.setattr(query, "datetime", Clock)
    monkeypatch.setattr(signed_cursor, "time", SimpleNamespace(time=lambda: Clock.tick / 1000))

    # Negative: identical ms bounds with Asia/Shanghai vs UTC must produce different input_digest.
    cst_period = normalize_performance_period({"period": "ytd", "as_of_date": "2026-03-10"}, report_now_ms=anchor_now_ms)
    utc_period = EvaluationWindow("statement", cst_period.effective_start_at_ms, cst_period.effective_end_exclusive_at_ms)
    cst_full = report(writer, facts, account="lx", period=cst_period)
    utc_full = report(writer, facts, account="lx", period=utc_period)
    assert cst_full["quality"]["input_digest"] != utc_full["quality"]["input_digest"]
    expected_sharpe = next(h for h in cst_full["homepage"] if h["currency"] == "USD")["risk"]["sharpe"]
    assert expected_sharpe["value"] is not None
    assert next(h for h in utc_full["homepage"] if h["currency"] == "USD")["risk"]["sharpe"]["value"] is None

    def verify_explicit_request(base_request):
        Clock.tick = anchor_now_ms
        p1, _ = call_bot(base_request)
        assert p1["period"]["reporting_timezone"] == "Asia/Shanghai"
        assert p1["period"]["freshness_status"] == "current" and "snapshot_status" not in p1["period"]
        assert p1["next_cursor"] and p1["homepage"][0]["currency"] == "HKD"

        # Advance wall clock past Beijing midnight (+10s, within cursor TTL) before fetching Page 2.
        Clock.tick = anchor_now_ms + 10_000
        p2, _ = call_bot({**base_request, "cursor": p1["next_cursor"]})
        assert not p2["next_cursor"] and p2["homepage"][0]["currency"] == "USD"
        assert p2["period"] == p1["period"]
        assert p2["quality"]["input_digest"] == p1["quality"]["input_digest"]
        usd_sharpe = p2["homepage"][0]["risk"]["sharpe"]
        assert usd_sharpe["value"] == f"{float(expected_sharpe['value']):.9f}" and not usd_sharpe["missing_reasons"]

        # Gaps view must keep identical matched_count and metric_gap_count across pages.
        Clock.tick = anchor_now_ms
        gaps_req = {**base_request, "eval_view": "gaps"}
        g1, _ = call_bot(gaps_req)
        assert g1["next_cursor"]
        Clock.tick = anchor_now_ms + 10_000
        g2, _ = call_bot({**gaps_req, "cursor": g1["next_cursor"]})
        assert g2["period"] == g1["period"] and g2["quality"]["input_digest"] == g1["quality"]["input_digest"]
        assert g2["pagination"]["matched_count"] == g1["pagination"]["matched_count"]
        assert g2["detail"].get("metric_gap_count") == g1["detail"].get("metric_gap_count")
        assert all(
            not (row.get("currency") == "USD" and row.get("indicator") == "strategy_sharpe")
            for row in g1["detail"].get("metric_gaps", []) + g2["detail"].get("metric_gaps", [])
        )
        return p1["next_cursor"]

    for req in (
        {"config_key": "us", "account": "lx", "basis": "evaluation", "period": "ytd", "as_of_date": "2026-03-10"},
        {"config_key": "us", "account": "lx", "basis": "evaluation", "period": "year", "year": 2026},
    ):
        verify_explicit_request(req)

    # Also verify HTTP service mode with X-OM-Evaluation-Replay-Ms across midnight.
    server = query_http.create_performance_query_server(
        config_key="us", config_path=config, token=TOKEN, port=0, evidence_file=evidence
    )
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "must-not-open"))
        cursor = verify_explicit_request(
            {"config_key": "us", "account": "lx", "basis": "evaluation", "period": "ytd", "as_of_date": "2026-03-10"}
        )

    # Negative: tampered legacy-format cursor with bool or non-positive effective_end_exclusive_at_ms is rejected.
    monkeypatch.delenv("OM_PERFORMANCE_SERVICE_URL")
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(evidence))
    Clock.tick = anchor_now_ms
    decoded = query_cursor.decode_evidence_cursor(cursor, query_cursor._key())
    for bad_end in (True, 1, 0):
        tampered = {**decoded, "page_cursor": json.dumps({
            "period": {**cst_full["period"], "effective_end_exclusive_at_ms": bad_end},
            "digest": cst_full["quality"]["input_digest"],
        })}
        bad_cursor = query_cursor.encode_cursor(tampered)
        with pytest.raises(AgentToolError, match="cursor_invalidated"):
            positions.OPTION_PERFORMANCE_REPORT_TOOL.call({
                "config_key": "us", "account": "lx", "basis": "evaluation",
                "period": "ytd", "as_of_date": "2026-03-10", "cursor": bad_cursor,
            })
