"""Normal generated runtime, real SQLite and immutable run files. No evidence provider stubs."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from domain.domain.performance.evaluation_window import EvaluationWindow
from src.application import query_cursor
from src.application.agent_tools import positions
from src.application.config_yaml import build_yaml_runtime_config_file
from src.application.futu_portfolio_context import build_futu_position_snapshot
from src.application.ledger.read_only_evidence import open_performance_query_repo
from src.application.performance import query, query_http
from src.infrastructure.option_performance_client import query_option_performance
from src.interfaces.cli import option_performance as cli
from src.interfaces.cli.main import parse_args
from test_evaluation_cutoff import NOW, ROLLING, TICK, behavior, control_screen
from test_evaluation_dispatch import call_bot
from test_evaluation_phase1 import START, END, example, option, report, val
from test_performance_query_service import TOKEN, _running


EXTERNAL = "31415926"
BASE = Path(__file__).resolve().parents[1]


def runtime(root, monkeypatch, market="us"):
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(root))
    for name in ("OM_PERFORMANCE_EVIDENCE_FILE", "OM_PERFORMANCE_SERVICE_URL", "OM_PERFORMANCE_SERVICE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(query_cursor, "_key", lambda: "synthetic-only")
    source = root / "config.yaml"
    template = (BASE / "configs/examples/config.yaml.example").read_text()
    source.write_text(template.replace("REPLACE_WITH_FUTU_ACCOUNT_ID", EXTERNAL))
    config = root / f"config.{market}.json"
    build_yaml_runtime_config_file(repo_root=BASE, market=market, config_path=source, output_config_path=config)

    class Clock(datetime):
        tick = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(cls.tick / 1000, tz)

    monkeypatch.setattr(query, "datetime", Clock)
    return config, Clock


def archive(root, run="regular", *, at=TICK, price=94, account="lx", external=EXTERNAL, shares=110,
            markets=("HK", "US"), raw_rows=None, mutate=None, metadata=None):
    state = root / "output_runs" / run / "accounts" / account / "state"
    state.mkdir(parents=True)
    instant = datetime.fromtimestamp(at / 1000, timezone.utc).isoformat()
    authority = {"logical_account": account, "futu_account_id": external, "trd_env": "REAL",
                 "market": "us", "status": "available"}
    stock = {"code": "US.SYNTH", "currency": "USD", "acc_id": external, "qty": shares,
             "nominal_price": price, "market_val": price * shares if price else None, "sec_type": "STOCK"}
    ref = {"broker_id": "futu", "account_label": account, "external_account_id": external,
           "broker_account_id": f"futu:REAL:{external}", "environment": "REAL"}
    book = build_futu_position_snapshot(rows=[stock] if raw_rows is None else raw_rows,
        markets=list(markets), asset_types=["stock", "option"], observed_at_utc=instant,
        broker_account_ref=ref, completeness="complete")
    assert not book["errors"], book["errors"]
    context = {"filters": {"account": account, "broker": "futu"}, "source_observed_at": instant,
               "portfolio_source_name": "futu", "source_account_identifiers": [external],
               "capacity_authority": authority, "position_snapshot_input": book,
               "capacity_identity_hash": hashlib.sha256(json.dumps(
                   authority, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}
    if mutate:
        mutate(context, book)
    payload = json.dumps(context).encode()
    digest = hashlib.sha256(payload).hexdigest()
    shared = {"run_id": run, "account": account, "account_config_sha256": "c" * 64}
    meta = {**shared, "schema_version": "prepared_portfolio_context.v1", "status": "ready",
            "portfolio_context_relpath": f"portfolio_context.{digest}.json", "payload_sha256": digest,
            "source_as_of_utc": instant, "prepared_at_utc": instant, "promoted_at_utc": instant,
            "portfolio_source_name": "futu", "portfolio_source_account": account}
    (state / meta["portfolio_context_relpath"]).write_bytes(payload)
    (state / "prepared_portfolio_context.v1.json").write_text(json.dumps({**meta, **(metadata or {})}))
    (state / "prepared_option_positions_context.json").write_text(json.dumps({
        **shared, "schema_version": "prepared_option_positions_context", "status": "ready"}))
    return state


def evaluate(writer, **kw):
    return report(writer, accounts=("lx",), account="lx", period=kw.pop("period", ROLLING), **kw)


@pytest.mark.parametrize("market", ["hk", "us"])
def test_normal_canonical_archive_all_dispatch(tmp_path, monkeypatch, market):
    config, clock = runtime(tmp_path, monkeypatch, market)
    writer, _ = example(tmp_path, mixed=True)
    archive(tmp_path, "old", at=TICK - 100, price=82)
    archive(tmp_path)
    archive(tmp_path, "tomorrow", at=NOW + 10, price=77)
    archive(tmp_path, "foreign", account="sy", at=NOW, price=999)
    archive(tmp_path, "changed", external="31415927", at=NOW, price=998)
    with writer._connect() as conn:
        before = list(conn.iterdump())
    direct = evaluate(writer, config_key=market)
    assert direct["quality"]["archive"]["status"] == "received"
    assert direct["period"]["valuation_end_at_ms"] == TICK
    assert val(behavior(direct), "known_subtotal") == 154
    assert behavior(direct)["net_pnl"]["value"] is None
    args = ["option-performance", "report", "--config-key", market, "--account", "lx", "--basis", "evaluation"]
    payload = {"config_key": market, "account": "lx", "basis": "evaluation"}

    def verify():
        clock.tick = NOW
        result = cli.handle_option_performance_command(parse_args(args))
        assert result == direct
        agent = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)[0]
        bot, visible = call_bot(payload)
        assert agent["period"] == bot["period"] == visible["period"] == direct["period"]
        assert visible["quality"]["input_digest"] == direct["quality"]["input_digest"]
        assert EXTERNAL not in json.dumps(visible)
        screen = control_screen(market)
        assert "持仓估值截至 2026-01-30 00:00:00.693" in screen.response_text and "+154" in screen.response_text
        clock.tick += 100
        assert call_bot(payload)[0]["period"]["valuation_end_at_ms"] == NOW + 10
        clock.tick = NOW

    verify()
    server = query_http.create_performance_query_server(config_key=market, config_path=config, token=TOKEN, port=0)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        assert query_option_performance(payload, url=url, token=TOKEN)[0] == direct
        verify()
    with writer._connect() as conn:
        assert list(conn.iterdump()) == before


def test_source_scope_and_historical_account_fallback(tmp_path):
    writer, _ = example(tmp_path)
    # The current writer prevents malformed rows. Model a retained older table.
    path = tmp_path / "historic.sqlite3"
    with writer._connect() as src, sqlite3.connect(path) as db:
        for name in ("trade_events", "assigned_stock_events"):
            db.execute(src.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0])
            rows = src.execute("SELECT * FROM " + name).fetchall()
            if rows:
                db.executemany(f"INSERT INTO {name} VALUES ({','.join('?' for _ in rows[0])})", rows)
        db.execute("UPDATE trade_events SET event_json='not even parseable' WHERE account='sy'")
        db.execute("UPDATE trade_events SET account=NULL WHERE event_id='put'")
    reader = open_performance_query_repo(path)
    scoped = reader.read_evaluation_inputs(accounts=("lx",), broker="富途")
    assert {r["event_id"] for r in scoped["trade_events"]} == {"put", "assignment", "cc", "close"}
    assert val(behavior(evaluate(reader)), "known_subtotal") == 254
    with sqlite3.connect(path) as db:
        db.execute("UPDATE trade_events SET event_json=json_set(event_json,'$.contract_key.account','wrong') WHERE event_id='cc'")
    with pytest.raises(ValueError):
        reader.read_evaluation_inputs(accounts=("lx",), broker="富途")


def test_automatic_archive_does_not_move_explicit_windows(tmp_path, monkeypatch):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    assert evaluate(writer)["quality"]["archive"]["status"] == "archive_absent"
    archive(tmp_path)
    statement = evaluate(writer, period=EvaluationWindow("statement", START, END))
    assert statement["period"]["valuation_end_at_ms"] == END
    assert val(behavior(statement), "known_subtotal") == 254
    exact = evaluate(writer, period=EvaluationWindow("observation", START - 1, TICK))
    assert val(behavior(exact), "known_subtotal") == 154


def test_two_currencies_need_same_clock(tmp_path, monkeypatch):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    writer.upsert_trade_event(option("hk", "open", 10, symbol="00700", currency="HKD"))
    archive(tmp_path, "us", markets=("US",))
    archive(tmp_path, "hk", at=TICK + 1, markets=("HK",), raw_rows=[])
    assert evaluate(writer)["period"]["snapshot_status"] == "unavailable"
    archive(tmp_path, "both")
    assert evaluate(writer)["period"]["valuation_end_at_ms"] == TICK


@pytest.mark.parametrize("problem", ["missing", "other-hash", "other-account", "mismatch", "filtered", "incomplete",
                                      "alias", "bad-currency", "tampered", "future", "bad-row", "simulated",
                                      "wrong-observation-time", "not-ready"])
def test_reject_bad_archive_without_moving_events(tmp_path, monkeypatch, problem):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)

    def change(ctx, book):
        if problem == "mismatch":
            ctx["capacity_identity_hash"] = "d" * 64
        elif problem == "filtered":
            book["scope"]["filtered"] = True
        elif problem == "incomplete":
            book["completeness"] = "partial"
        elif problem == "alias":
            book["broker_account_ref"]["account_label"] = "different"
        elif problem == "bad-currency":
            book["rows"][0]["instrument_ref"]["currency"] = "HKD"
        elif problem == "bad-row":
            book["rows"][0]["source_row"]["acc_id"] = "111"
        elif problem == "simulated":
            book["broker_account_ref"]["environment"] = "SIMULATE"
        elif problem == "wrong-observation-time":
            book["source_evidence"][0]["received_at_ms"] = NOW + 1
    meta = {"account_config_sha256": "b" * 64} if problem == "other-hash" else {}
    state = archive(tmp_path, mutate=change, metadata=meta, at=NOW + 1 if problem == "future" else TICK,
                    external="111" if problem == "other-account" else EXTERNAL)
    if problem == "missing":
        (state / "prepared_option_positions_context.json").unlink()
    if problem == "not-ready":
        path = state / "prepared_option_positions_context.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "status": "unavailable"}))
    if problem == "tampered":
        next(state.glob("portfolio_context.*.json")).write_text("{}")
    result = evaluate(writer)
    assert result["period"]["snapshot_status"] == "unavailable"
    assert val(behavior(result), "known_subtotal") == 254
    assert result["quality"]["archive"]["status"] == ("archive_absent" if problem == "future" else "archive_unverified")


@pytest.mark.parametrize("higher", ["different", "withdrawn", "missing", "partial", "corrected", "invalid", "duplicate"])
def test_whole_archive_revision_and_price_conflict(tmp_path, monkeypatch, higher):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    archive(tmp_path, "earlier", at=TICK - 10, price=90)
    archive(tmp_path, "original")
    changes = {"withdrawn": {"revision": 2, "withdrawn": True}, "invalid": {"revision": 0},
               "partial": {"revision": 2, "completeness": "partial"}, "corrected": {"revision": 2},
               "missing": {"revision": 2}}
    archive(tmp_path, "other", price={"missing": None, "duplicate": 94}.get(higher, 95),
            mutate=lambda ctx, book: book.update(changes.get(higher, {})))
    result = evaluate(writer)
    prior = higher in ("withdrawn", "partial", "invalid")
    assert result["period"]["valuation_end_at_ms"] == (TICK - 10 if prior else TICK)
    amount = -246 if prior else 154 if higher == "duplicate" else 254
    assert val(behavior(result), "known_subtotal") == amount
    gaps = behavior(result)["missing_sources"]
    assert gaps == (2 if higher in ("different", "missing") else 1)


def test_explicit_empty_book_can_cut_but_cannot_supply_a_price(tmp_path, monkeypatch):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    archive(tmp_path, raw_rows=[])
    data = evaluate(writer)
    assert data["period"]["valuation_end_at_ms"] == TICK
    assert val(behavior(data), "known_subtotal") == 254
    assert behavior(data)["missing_sources"] == 2


def contract(price, size=1, multiplier=100, side="short"):
    count = -size if side == "short" else size
    return {"acc_id": EXTERNAL, "code": "US.SYNTH261030P95000", "stock_owner": "US.SYNTH", "currency": "USD",
            "sec_type": "OPTION", "option_type": "PUT", "option_strike_price": 95, "expiration_ymd": "2026-10-30",
            "options_per_contract": multiplier, "position_side": side, "qty": count,
            "nominal_price": price, "market_val": price * count * multiplier}


@pytest.mark.parametrize("bad", ["size", "side", "multiplier", "value", "conflict", "future", "partial", None])
def test_option_price_requires_all_open_shares_at_the_exact_endpoint(tmp_path, monkeypatch, bad):
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    runtime(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    writer.upsert_trade_event(option("p1", "open", -8, price="5"))
    writer.upsert_trade_event(option("p2", "open", 1, price="4"))
    archive(tmp_path, "opening", at=START - 1, raw_rows=[contract(3)])
    row = contract(1, 1 if bad == "size" else 2, 150 if bad == "multiplier" else 100,
                   "long" if bad == "side" else "short")
    if bad == "value":
        row["market_val"] = -201
    archive(tmp_path, "closing", at=NOW + 1 if bad == "future" else TICK, raw_rows=[row])
    if bad in ("conflict", "partial"):
        archive(tmp_path, "conflict", raw_rows=[contract(2, 2)] if bad == "conflict" else [])
    result = evaluate(writer)
    totals = behavior(result)
    if not bad:
        assert val(totals, "net_pnl") == 500 and totals["missing_lots"] == 0
    else:
        assert totals["missing_lots"] == 2 and totals["known_subtotal"]["value"] is None
    if bad != "future":
        assert result["period"]["valuation_end_at_ms"] == TICK


@pytest.mark.parametrize("market", ["hk", "us"])
def test_three_views_across_configured_dispatch_and_signed_replay(tmp_path, monkeypatch, market):
    from src.application.agent_tool_contracts import AgentToolError
    config, clock = runtime(tmp_path, monkeypatch, market)
    writer, _ = example(tmp_path, mixed=True)
    for event in (option("put-old", "open", -2, price="5", strategy=None),
                  option("put-exit", "close", 0, price="1", target="put-old"),
                  option("hk-old", "open", -3, symbol="00700", currency="HKD", price="2"),
                  option("hk-out", "close", 2, symbol="00700", currency="HKD", target="hk-old", price="1"),
                  option("hk-new", "open", 3, symbol="00388", currency="HKD", price="1.4"),
                  option("hk-sale", "close", 10, symbol="00388", currency="HKD", target="hk-new", price=".4")):
        writer.upsert_trade_event(event)
    archive(tmp_path, "opening", at=START - 1, raw_rows=[contract(3)])
    archive(tmp_path)
    single = evaluate(writer, broker="futu", config_key=market)
    usd = behavior(single)
    assert val(usd, "known_subtotal") == 354
    assert val(usd["by_opening"]["new"], "known_subtotal") == 154
    assert val(usd["by_opening"]["carry_in"], "net_pnl") == 200
    payload = {"basis": "evaluation", "account": "lx", "broker": "futu", "config_key": market}
    cli_args = ["option-performance", "report", "--config-key", market, "--account", "lx", "--broker", "futu"]

    def verify(suffix):
        clock.tick = NOW
        assert cli.handle_option_performance_command(parse_args([*cli_args, "--basis", "evaluation"])) == single
        first, visible = call_bot(payload)
        assert first["quality"]["archive"]["status"] == "received"
        assert first["next_cursor"] and first["next_cursor"] == visible["next_cursor"]
        assert first["quality"]["input_digest"] == single["quality"]["input_digest"]
        hk, = first["homepage"]
        assert hk["currency"] == "HKD" and val(hk["behavior"], "known_subtotal") == 100
        assert hk["behavior"]["by_opening"]["carry_in"]["missing_lots"] == 1
        assert hk["behavior"]["by_opening"]["carry_in"]["net_pnl"]["value"] is None
        for title in ("/income lx 评价", "/income lx 评价 行为"):
            message = control_screen(market, title).response_text
            assert all(label in message for label in ("今年新开交易", "往年带入交易", "持仓估值截至")), message
            if title.endswith("评价"):
                assert all(label in message for label in ("今年整体表现", "+200", "+154"))
            else:
                assert "卖 Put" in message and "+100" in message
        gaps = control_screen(market, "/income lx 评价 待核").response_text
        assert "往年带入交易" in gaps and "缺期初价" in gaps
        # The new file is beyond the signed request. It may advance a new query, never this page.
        archive(tmp_path, "later-" + suffix, at=NOW + 10, price=93)
        clock.tick += 5000
        next_page, model = call_bot({**payload, "cursor": first["next_cursor"]})
        assert next_page["period"] == model["period"] == single["period"]
        assert next_page["quality"] == first["quality"]
        assert val(behavior(next_page), "known_subtotal") == 354
        assert not next_page["next_cursor"]
        assert call_bot(payload)[0]["period"]["valuation_end_at_ms"] == NOW + 10
        clock.tick = NOW
        return first["next_cursor"]

    verify("local")
    server = query_http.create_performance_query_server(config_key=market, config_path=config, token=TOKEN, port=0)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(tmp_path / "never-read"))
        assert query_option_performance(payload, url=url, token=TOKEN)[0] == single
        cursor = verify("remote")
        exact = query_option_performance({**payload, "window_kind": "statement", "start_at_ms": START,
                                          "end_at_ms": END}, url=url, token=TOKEN)[0]
        assert exact["period"]["valuation_end_at_ms"] == END and "snapshot_status" not in exact["period"]
        for basis in ("terminated", "opening_cohort", "cashflow"):
            legacy = {**payload, "basis": basis, "period": "ytd"}
            before = query_option_performance(legacy, url=url, token=TOKEN)[0]
            assert before["basis"] == basis and before["period"]["end_exclusive_at_ms"] == END
            assert before == cli.handle_option_performance_command(parse_args([*cli_args, "--period", "ytd", "--basis", basis]))
        assert control_screen(market, "/income lx").result["data"]["period"]["kind"] == "mtd"
        archive(tmp_path, "revision", price=96, mutate=lambda ctx, book: book.update(revision=2))
        with pytest.raises(AgentToolError, match="cursor_invalidated"):
            positions.OPTION_PERFORMANCE_REPORT_TOOL.call({**payload, "cursor": cursor})
        assert val(behavior(query_option_performance(payload, url=url, token=TOKEN)[0]), "known_subtotal") == 554


def test_native_marks_are_account_and_venue_bound_and_revised_before_use(tmp_path, monkeypatch):
    from dataclasses import replace
    from domain.domain.performance.models import EvidenceEnvelope, ValuationMarkFact, OptionInstrumentKey
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.infrastructure.performance_evidence_sqlite import PerformanceEvidenceSQLiteRepository
    runtime(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    event = option("open", "open", 4, price="5", strategy=None)
    writer.upsert_trade_event(event)
    archive(tmp_path)
    ref = OptionInstrumentKey.from_contract_key(event.contract_key, currency="USD", multiplier=100)
    proof = {"account": "lx", "broker": "futu", "price_basis": "broker_book", "balance_boundary": "after_events"}
    original = ValuationMarkFact(fact_id="opening", instrument=ref, price="3", mark_kind="broker_book",
        effective_at_ms=TICK, observed_at_ms=TICK, source="broker_snapshot", source_id="observed", raw=proof)
    revised = replace(original, fact_id="updated", revision=2, supersedes_fact_id="opening", price="1")
    foreign = replace(original, fact_id="foreign", source_id="foreign", raw={**proof, "account": "sy"})
    other = replace(original, fact_id="other", source_id="other", raw={**proof, "broker": "longbridge"})
    evidence = PerformanceEvidenceSQLiteRepository(writer.db_path)
    evidence.import_envelope(EvidenceEnvelope(valuation_marks=(original, revised, foreign, other)), apply=True,
                             migrated_at_ms=END)
    reader = open_performance_query_repo(writer.db_path)
    selected = reader.read_evaluation_inputs(accounts=("lx",), broker="富途")["performance_valuation_marks"]
    assert {r["fact_id"] for r in selected} == {"opening", "updated"}
    result = evaluate(writer, broker="moomoo")
    assert val(behavior(result), "net_pnl") == 400
    assert result["period"]["valuation_end_at_ms"] == TICK
    assert behavior(result)["pending_strategy_lots"] == 0 and not behavior(result)["documented_lots"]


def test_selected_account_cannot_hide_a_physical_alias_or_change_the_runtime_root(tmp_path, monkeypatch):
    from src.application.agent_tool_config import load_runtime_config
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    archive(tmp_path)
    _, cfg = load_runtime_config(config_key="us")
    cfg["accounts"] = ["lx", "test-alias"]
    cfg["account_settings"]["test-alias"] = cfg["account_settings"]["lx"]
    data = evaluate(writer, evaluation_config=cfg)
    assert data["quality"]["archive"]["status"] == "archive_scope_unverified"
    assert data["period"]["snapshot_status"] == "unavailable"
    cfg["accounts"] = ["lx"]
    cfg["config_source_path"] = str(tmp_path / "other" / "config.us.json")
    data = evaluate(writer, evaluation_config=cfg)
    assert data["quality"]["archive"]["status"] == "archive_root_mismatch"
    assert val(behavior(data), "known_subtotal") == 254


def test_explicit_receipt_owns_its_boundary_but_supplementary_income_can_use_an_archive(tmp_path, monkeypatch):
    from test_evaluation_cutoff import book
    from test_evaluation_behavior import BOOK
    runtime(tmp_path, monkeypatch)
    writer, facts = example(tmp_path, mixed=True)
    archive(tmp_path)
    signed = {"schema_version": facts["schema_version"], "physical_account_bindings": [BOOK],
              "custody_observations": [book(TICK - 1)]}
    bound = report(writer, signed, period=ROLLING, account="lx")
    assert bound["period"]["valuation_end_at_ms"] == TICK - 1
    assert bound["quality"]["archive"]["status"] == "operator_bound"
    dividend = {"schema_version": facts["schema_version"], "corporate_actions_and_income": [
        {**facts["corporate_actions_and_income"][0], "start_at_ms": START - 1,
         "end_at_ms": TICK, "event_inclusion": "(start,end]"}]}
    backed = report(writer, dividend, period=ROLLING, account="lx")
    assert backed["period"]["valuation_end_at_ms"] == TICK
    assert val(behavior(backed), "net_pnl") == 154
    assert behavior(backed)["by_opening"]["new"]["missing_sources"] == 0


def test_historical_tables_without_account_columns_still_select_before_decoding(tmp_path):
    from test_evaluation_inventory_proof import direct_sale
    writer, _ = example(tmp_path)
    path = tmp_path / "indexless.sqlite3"
    with writer._connect() as src, sqlite3.connect(path) as db:
        db.execute("CREATE TABLE trade_events(event_json TEXT, trade_time_ms INTEGER, event_id TEXT)")
        db.execute("CREATE TABLE assigned_stock_events(event_json TEXT, trade_time_ms INTEGER, stock_event_id TEXT)")
        db.executemany("INSERT INTO trade_events VALUES(?,?,?)",
                       src.execute("SELECT event_json, trade_time_ms, event_id FROM trade_events"))
        for owner in ("lx", "sy"):
            sale = direct_sale(account=owner, stock_event_id=f"sale-{owner}")
            db.execute("INSERT INTO assigned_stock_events VALUES(?,?,?)",
                       (json.dumps(sale), sale["trade_time_ms"], sale["stock_event_id"]))
    before = path.read_bytes()
    reader = open_performance_query_repo(path)
    selected = reader.read_evaluation_inputs(accounts=("lx",), broker="futu")
    assert {r["contract_key"]["account"] for r in selected["trade_events"]} == {"lx"}
    assert len(selected["trade_events"]) == 4
    assert [r["account"] for r in selected["assigned_stock_events"]] == ["lx"]
    assert evaluate(reader)["quality"]["source_status"]["assigned_stock_events"] == "received"
    assert path.read_bytes() == before


@pytest.mark.parametrize("code", ["US.SYNTH261030C95000", "US.SYNTH261030P85000", "US.SYNTH261031P95000",
                                  "HK.SYNTH261030P95000", "US.OTHER261030P95000", "US.SYNTH1261030P95000"])
def test_conflicting_contract_cannot_price_a_put_or_move_an_unrelated_stock(tmp_path, monkeypatch, code):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    writer.upsert_trade_event(option("current", "open", 20, price="4"))
    stock = {"code": "US.SYNTH", "currency": "USD", "acc_id": EXTERNAL, "qty": 110,
             "nominal_price": 94, "market_val": 10340, "sec_type": "STOCK"}
    archive(tmp_path, "prior", at=TICK - 20, price=90)
    archive(tmp_path, "end", raw_rows=[stock, {**contract(1), "code": code}])
    data = evaluate(writer, eval_view="trade")
    view = behavior(data)
    assert data["period"]["valuation_end_at_ms"] == TICK
    assert val(view, "known_subtotal") == 154 and view["net_pnl"]["value"] is None
    leg, = [r for r in data["detail"]["rows"] if r["open_event_id"] == "current"]
    assert leg["value"]["value"] is None and leg["missing_price_at"] == ["closing"]


@pytest.mark.parametrize("alias,field", [
    ("account_id", "acc_id"), ("trade_acc_id", "acc_id"), ("trd_acc_id", "acc_id"), ("accID", "acc_id"),
    ("stock_code", "code"), ("symbol", "code"), ("quantity", "qty"), ("hold_qty", "qty"), ("shares", "qty"),
    ("currency_code", "currency"), ("ccy", "currency"),
])
def test_native_position_aliases_preserve_the_latest_verified_book(tmp_path, monkeypatch, alias, field):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    archive(tmp_path, "earlier", at=TICK - 100, price=90)
    stock = {"code": "US.SYNTH", "currency": "USD", "acc_id": EXTERNAL, "qty": 110,
             "nominal_price": 94, "market_val": 10340, "sec_type": "STOCK"}
    stock[alias] = stock.pop(field)
    archive(tmp_path, "latest", raw_rows=[stock])
    result = evaluate(writer)
    assert result["period"]["valuation_end_at_ms"] == TICK
    assert val(behavior(result), "known_subtotal") == 154


@pytest.mark.parametrize("extra", [{"account_id": "123"}, {"stock_code": "US.OTHER"},
                                   {"quantity": 111}, {"currency_code": "HKD"}])
def test_native_position_conflicting_alias_is_not_a_certified_book(tmp_path, monkeypatch, extra):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    archive(tmp_path, raw_rows=[{"code": "US.SYNTH", "currency": "USD", "acc_id": EXTERNAL, "qty": 110,
        "nominal_price": 94, "market_val": 10340, "sec_type": "STOCK", **extra}])
    data = evaluate(writer)
    assert data["period"]["snapshot_status"] == "unavailable"
    assert val(behavior(data), "known_subtotal") == 254


@pytest.mark.parametrize("endpoints", [["opening"], ["closing"], ["opening", "closing"]])
def test_conflicting_marks_preserve_the_exact_endpoint_through_queries(tmp_path, monkeypatch, endpoints):
    from domain.domain.performance.models import OptionInstrumentKey
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from test_evaluation_openings import mark, period_window
    runtime(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    carried = option("prior", "open", -2, price="5")
    writer.upsert_trade_event(carried)
    archive(tmp_path, "start", at=START - 1, raw_rows=[contract(3)])
    archive(tmp_path, "end", raw_rows=[contract(1)])
    key = OptionInstrumentKey.from_contract_key(carried.contract_key, currency="USD", multiplier=100)
    facts = {"schema_version": "performance_evaluation_evidence.v1", "supplemental_valuation_marks": [
        {**mark(period_window("observation"), key.instrument_key, 2, end=which == "closing"),
         "effective_at_ms": START - 1 if which == "opening" else TICK} for which in endpoints]}
    path = tmp_path / "claims.json"
    path.write_text(json.dumps(facts))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(path))
    for view in ("trade", "gaps"):
        result = report(writer, facts, accounts=("lx",), account="lx", period=ROLLING, eval_view=view)
        assert behavior(result)["missing_sources"] == 1
        assert behavior(result)["gap_counts"]["valuation_fact_conflict"] == 1
        model = call_bot({"basis": "evaluation", "config_key": "us", "account": "lx", "eval_view": view})[1]
        for rows in (result["detail"]["rows"], model["rows"]):
            row, = rows
            assert row["missing_price_at"] == endpoints
            assert "valuation_fact_conflict" in row["value"]["missing_reasons"]
    text = control_screen("us", "/income lx 评价 待核").response_text
    assert ("缺期初价" in text) == ("opening" in endpoints)
    assert ("缺期末价" in text) == ("closing" in endpoints)


@pytest.mark.parametrize("code,expected", [("HK.TCH261030P95000", 1500), ("HK.MET261030P95000", None)])
def test_recognized_hong_kong_root_alias_and_actual_contract_size(tmp_path, monkeypatch, code, expected):
    from dataclasses import replace
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    runtime(tmp_path, monkeypatch, "hk")
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    original = option("p", "open", 1, price="4", symbol="00700", currency="HKD")
    writer.upsert_trade_event(replace(original, multiplier=500))
    row = {**contract(1, multiplier=500), "stock_owner": "HK.00700", "code": code, "currency": "HKD"}
    for key, alias in (("code", "stock_code"), ("currency", "ccy"), ("qty", "hold_qty"), ("acc_id", "accID")):
        row[alias] = row.pop(key)
    archive(tmp_path, "closing", raw_rows=[row])
    result = cli.handle_option_performance_command(parse_args([
        "option-performance", "report", "--basis", "evaluation", "--config-key", "hk", "--account", "lx"]))
    assert result["period"]["valuation_end_at_ms"] == TICK
    home, = result["homepage"]
    assert home["currency"] == "HKD"
    amount = home["behavior"]["net_pnl"]
    if expected is None:
        assert amount["value"] is None
    else:
        assert val(home["behavior"], "net_pnl") == expected


def test_disputed_income_is_the_only_period_link_to_an_old_opening(tmp_path, monkeypatch):
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from test_evaluation_phase1 import DAY, SCOPE
    runtime(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    for event in (option("prior", "open", -4, price="5"), option("old-exit", "close", -2, price="1", target="prior"),
                  option("new", "open", 1, price="2"), option("new-exit", "close", 3, price="1", target="new")):
        writer.upsert_trade_event(event)
    archive(tmp_path, raw_rows=[])
    claim = {**SCOPE, "kind": "interest", "fact_id": "source", "net_amount": "3", "amount_verified": True,
             "at_ms": START + DAY * 3, "recognition": "booked", "source_open_event_id": "prior",
             "policy_allowed": True, "attribution_verified": True, "already_included": False}
    path = tmp_path / "claims.json"
    path.write_text(json.dumps({"schema_version": "performance_evaluation_evidence.v1",
        "corporate_actions_and_income": [claim, {**claim, "source_open_event_id": "new"}]}))
    monkeypatch.setenv("OM_PERFORMANCE_EVIDENCE_FILE", str(path))
    data = call_bot({"basis": "evaluation", "config_key": "us", "account": "lx"})[0]
    view = behavior(data)
    prior = view["by_opening"]["carry_in"]
    assert prior["lots"] == prior["missing_lots"] == 1 and prior["sources"] == 0
    assert val(view, "known_subtotal") == 100 and view["net_pnl"]["value"] is None
    assert view["missing_sources"] == 1 and view["sources"] == 2
    text = control_screen("us").response_text
    assert "往年带入交易 · 1 批" in text and "无法挂接 · 1 条" in text


@pytest.mark.parametrize("mode", ["clean", "bad-strike", "bad-side", "reversed", "no-older",
                                  "duplicate", "repeated-code"])
def test_conflicting_terms_cannot_turn_a_distinct_code_into_a_duplicate_book(tmp_path, monkeypatch, mode):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    for side in ("put", "call"):
        writer.upsert_trade_event(option(side + "-leg", "open", 21, symbol="DUAL", option_type=side, price="4"))
    writer.upsert_trade_event(option("independent", "open", 21, symbol="OTHER", price="3"))
    stock = dict(code="US.SYNTH", currency="USD", acc_id=EXTERNAL, qty=110,
                 nominal_price=94, market_val=10340, sec_type="STOCK")
    put = dict(contract(1), code="US.DUAL261030P95000", stock_owner="US.DUAL")
    call = dict(contract(2), code="US.DUAL261030C95000", stock_owner="US.DUAL", option_type="CALL")
    other = dict(contract(1), code="US.OTHER261030P95000", stock_owner="US.OTHER")
    if mode != "no-older":
        archive(tmp_path, "previous", at=TICK - 86400000, raw_rows=[
            dict(stock, nominal_price=90, market_val=9900), put, call, other])
    wrong = dict(call, option_type="PUT")
    variants = {"clean": [put, call], "bad-strike": [put, dict(call, option_strike_price=85)],
                "bad-side": [put, wrong], "reversed": [wrong, put], "no-older": [put, wrong],
                "duplicate": [put, put], "repeated-code": [put, dict(put, option_type="CALL")]}
    archive(tmp_path, "end", raw_rows=[stock, *variants[mode], other])
    data = evaluate(writer, eval_view="trade")
    if mode in ("duplicate", "repeated-code"):
        assert data["period"]["valuation_end_at_ms"] == TICK - 86400000
        assert data["quality"]["archive"]["rejected"] == {"archive_position_unverified": 1}
        return
    assert data["period"]["valuation_end_at_ms"] == TICK
    assert data["quality"]["archive"]["rejected"] == {}
    rows = {(row["open_event_id"], row["source_kind"]): row for row in data["detail"]["rows"]}
    assert val(rows["put", "stock"], "value") == -100
    assert val(rows["independent", "option"], "value") == 200
    assert val(behavior(data), "known_subtotal") == {"clean": 854, "bad-strike": 654}.get(mode, 354)
    for leg in ("put", "call"):
        row = rows[leg + "-leg", "option"]
        if mode == "clean" or (leg == "put" and mode == "bad-strike"):
            assert val(row, "value") == (300 if leg == "put" else 200)
        else:
            assert row["value"]["value"] is None and row["missing_price_at"] == ["closing"]


@pytest.mark.parametrize("cn_currency", ["CNY", "CNH", None])
def test_archive_accepts_cn_alongside_hk_us_and_records_excluded_markets(tmp_path, monkeypatch, cn_currency):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    us_stock = {"code": "US.SYNTH", "currency": "USD", "acc_id": EXTERNAL, "qty": 110,
                "nominal_price": 94, "market_val": 10340, "sec_type": "STOCK"}
    cn_stock = {"code": "SH.600519", "acc_id": EXTERNAL, "qty": 100,
                "nominal_price": 1500, "market_val": 150000, "sec_type": "STOCK"}
    if cn_currency is not None:
        cn_stock["currency"] = cn_currency
    archive(tmp_path, "mixed-cn", markets=("CN", "HK", "US"), raw_rows=[us_stock, cn_stock])
    result = evaluate(writer)
    assert result["quality"]["archive"]["status"] == "received"
    assert result["quality"]["archive"]["excluded_markets"] == ["CN"]
    assert result["period"]["valuation_end_at_ms"] == TICK
    assert val(behavior(result), "known_subtotal") == 154


@pytest.mark.parametrize("bad_case", [
    "cn-only", "unknown-market", "empty-markets", "spoofed-us-as-cn",
    "cn-usd-currency", "cn-symbol-mismatch", "cn-simulate-env",
])
def test_archive_rejects_invalid_markets_and_spoofed_cn_rows(tmp_path, monkeypatch, bad_case):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    us_stock = {"code": "US.SYNTH", "currency": "USD", "acc_id": EXTERNAL, "qty": 110,
                "nominal_price": 94, "market_val": 10340, "sec_type": "STOCK"}
    cn_stock = {"code": "SH.600519", "currency": "CNY", "acc_id": EXTERNAL, "qty": 100,
                "nominal_price": 1500, "market_val": 150000, "sec_type": "STOCK"}
    if bad_case == "cn-only":
        archive(tmp_path, markets=("CN",), raw_rows=[cn_stock])
    elif bad_case == "unknown-market":
        archive(tmp_path, markets=("HK", "US"), raw_rows=[us_stock],
                mutate=lambda _ctx, book: book["scope"].update(markets=["HK", "JP", "US"]))
    elif bad_case == "empty-markets":
        archive(tmp_path, markets=("HK", "US"), raw_rows=[us_stock],
                mutate=lambda _ctx, book: book["scope"].update(markets=[]))
    elif bad_case == "spoofed-us-as-cn":
        def spoof(_ctx, book):
            book["rows"][0]["instrument_ref"]["market"] = "CN"
        archive(tmp_path, markets=("CN", "HK", "US"), raw_rows=[us_stock], mutate=spoof)
    elif bad_case == "cn-usd-currency":
        archive(tmp_path, markets=("CN", "HK", "US"),
                raw_rows=[us_stock, {**cn_stock, "currency": "USD"}])
    elif bad_case == "cn-symbol-mismatch":
        def bad_sym(_ctx, book):
            book["rows"][1]["instrument_ref"]["symbol"] = "SZ.000001"
        archive(tmp_path, markets=("CN", "HK", "US"), raw_rows=[us_stock, cn_stock], mutate=bad_sym)
    elif bad_case == "cn-simulate-env":
        def bad_env(_ctx, book):
            book["rows"][1]["source_row"]["tradeEnv"] = "SIMULATE"
        archive(tmp_path, markets=("CN", "HK", "US"), raw_rows=[us_stock, cn_stock], mutate=bad_env)
    result = evaluate(writer)
    assert result["period"]["snapshot_status"] == "unavailable"
    assert result["quality"]["archive"]["status"] == "archive_unverified"


@pytest.mark.parametrize("corrupt_raw", ["{not-json", "", "[]", b"\x80\xff"])
def test_corrupted_valuation_mark_isolates_unrelated_instrument_and_fails_closed_for_target(
    tmp_path, monkeypatch, corrupt_raw,
):
    from dataclasses import replace
    from domain.domain.performance.models import EvidenceEnvelope, OptionInstrumentKey, ValuationMarkFact
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.infrastructure.performance_evidence_sqlite import PerformanceEvidenceSQLiteRepository

    runtime(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    event = option("open", "open", 4, price="5", strategy=None)
    writer.upsert_trade_event(event)
    archive(tmp_path)
    target_key = OptionInstrumentKey.from_contract_key(event.contract_key, currency="USD", multiplier=100)
    other_key = OptionInstrumentKey("OTHER", "put", "50", "2026-10-30", "USD", "100")
    proof = {"account": "lx", "broker": "futu", "price_basis": "broker_book", "balance_boundary": "after_events"}
    good = ValuationMarkFact(
        fact_id="good-lx", instrument=target_key, price="1", mark_kind="broker_book",
        effective_at_ms=TICK, observed_at_ms=TICK, source="broker_snapshot", source_id="lx-1", raw=proof,
    )
    unrelated = ValuationMarkFact(
        fact_id="bad-other", instrument=other_key, price="2", mark_kind="broker_book",
        effective_at_ms=TICK, observed_at_ms=TICK, source="broker_snapshot", source_id="sy-other",
        raw={**proof, "account": "sy"},
    )
    sy_same = replace(good, fact_id="sy-same", source_id="sy-same", raw={**proof, "account": "sy"})
    evidence = PerformanceEvidenceSQLiteRepository(writer.db_path)
    evidence.import_envelope(EvidenceEnvelope(valuation_marks=(good, unrelated, sy_same)), apply=True, migrated_at_ms=END)
    with sqlite3.connect(writer.db_path) as conn:
        # Unrelated instrument has malformed/BLOB JSON; sy's same-instrument row has valid JSON but corrupted price.
        conn.execute("UPDATE performance_valuation_marks SET raw_json = ? WHERE fact_id = 'bad-other'", (corrupt_raw,))
        conn.execute("UPDATE performance_valuation_marks SET price_text = '999' WHERE fact_id = 'sy-same'")
    scoped = open_performance_query_repo(writer.db_path).read_evaluation_inputs(accounts=("lx",), broker="futu")
    assert {r["fact_id"] for r in scoped["performance_valuation_marks"]} == {"good-lx", "bad-other"}
    assert next(r for r in scoped["performance_valuation_marks"] if r["fact_id"] == "bad-other")["_invalid_fact"] is True
    result = evaluate(writer, broker="futu")
    assert val(behavior(result), "net_pnl") == 400
    assert result["quality"]["input_digest"]

    # Now corrupt a rev-2 mark on lx's own target instrument: must fail closed, never silently fall back to rev-1.
    target_rev2 = replace(good, fact_id="bad-target", source_id="lx-2", revision=2, supersedes_fact_id="good-lx")
    with sqlite3.connect(writer.db_path) as conn:
        conn.execute("DELETE FROM performance_valuation_marks WHERE fact_id IN ('bad-other', 'sy-same')")
    evidence.import_envelope(EvidenceEnvelope(valuation_marks=(target_rev2,)), apply=True, migrated_at_ms=END)
    with sqlite3.connect(writer.db_path) as conn:
        conn.execute("UPDATE performance_valuation_marks SET raw_json = ? WHERE fact_id = 'bad-target'", (corrupt_raw,))
    degraded = evaluate(writer, broker="futu")
    assert behavior(degraded)["net_pnl"]["value"] is None
    assert behavior(degraded)["gap_counts"]["valuation_fact_conflict"] == 1


@pytest.mark.parametrize("corrupt_raw", ["{not-json", b"\x80\xff"])
def test_corrupted_fx_rate_row_isolates_other_currency_and_flags_affected_currency(tmp_path, monkeypatch, corrupt_raw):
    from domain.domain.performance.models import EvidenceEnvelope, FXRateFact
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.infrastructure.performance_evidence_sqlite import PerformanceEvidenceSQLiteRepository

    runtime(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    writer.upsert_trade_event(option("open", "open", 4, price="5"))
    writer.upsert_trade_event(option("close", "close", 6, price="1", target="open"))
    archive(tmp_path, raw_rows=[])
    usd = FXRateFact("fx-usd", "USD", "CNY", "7.2", "spot", START + 4 * 86400000, TICK, "official_close", "u1")
    usd2 = FXRateFact("fx-usd-2", "USD", "CNY", "7.2", "spot", START + 6 * 86400000, TICK, "official_close", "u2")
    hkd = FXRateFact("fx-hkd", "HKD", "CNY", "0.92", "spot", START + 4 * 86400000, TICK, "official_close", "h1")
    PerformanceEvidenceSQLiteRepository(writer.db_path).import_envelope(
        EvidenceEnvelope(fx_rates=(usd, usd2, hkd)), apply=True, migrated_at_ms=END,
    )
    with sqlite3.connect(writer.db_path) as conn:
        conn.execute("UPDATE performance_fx_rate_facts SET raw_json = ? WHERE fact_id = 'fx-hkd'", (corrupt_raw,))
    res = evaluate(writer, broker="futu", eval_view="trade")
    assert val(behavior(res), "net_pnl") == 400
    assert val(res["detail"]["rows"][0], "cny") == 2880

    with sqlite3.connect(writer.db_path) as conn:
        conn.execute("UPDATE performance_fx_rate_facts SET raw_json = ? WHERE fact_id = 'fx-usd'", (corrupt_raw,))
    res_usd_bad = evaluate(writer, broker="futu", eval_view="trade")
    assert val(behavior(res_usd_bad), "net_pnl") == 400
    assert res_usd_bad["detail"]["rows"][0]["cny"]["value"] is None
    assert "historical_fx_conflict" in res_usd_bad["detail"]["rows"][0]["cny"]["missing_reasons"]


def test_read_evaluation_inputs_rejects_empty_event_json_in_strict_mode(tmp_path):
    writer, _ = example(tmp_path)
    path = tmp_path / "empty_json.sqlite3"
    with writer._connect() as src, sqlite3.connect(path) as db:
        for name in ("trade_events", "assigned_stock_events"):
            db.execute(src.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0])
        db.execute(
            "INSERT INTO assigned_stock_events(stock_event_id, account, event_json, trade_time_ms, created_at_ms, updated_at_ms) "
            "VALUES ('bad-empty', 'lx', '', 1, 1, 1)"
        )
    reader = open_performance_query_repo(path)
    with pytest.raises(ValueError):
        reader.read_evaluation_inputs(accounts=())
    with pytest.raises((ValueError, sqlite3.OperationalError)):
        reader.read_evaluation_inputs(accounts=("lx",))


def test_malformed_observed_at_in_one_run_does_not_abort_valid_runs(tmp_path, monkeypatch):
    runtime(tmp_path, monkeypatch)
    writer, _ = example(tmp_path, mixed=True)
    archive(tmp_path, "good-run")
    archive(tmp_path, "bad-ts-run", mutate=lambda _ctx, book: book.update(observed_at_utc="not-a-timestamp"))
    result = evaluate(writer)
    assert result["quality"]["archive"]["status"] == "received"
    assert result["quality"]["archive"]["rejected"]["archive_receipt_unverified"] == 1
    assert result["period"]["valuation_end_at_ms"] == TICK
    assert val(behavior(result), "known_subtotal") == 154


@pytest.mark.parametrize("bad_kind", ["malformed_stock", "revision_conflict"])
def test_archived_option_marks_blocked_by_overlapping_invalid_or_disputed_stock_book(
    tmp_path, monkeypatch, bad_kind,
):
    from src.application.futu_position_book import evidence_digest
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    runtime(tmp_path, monkeypatch)
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    writer.upsert_trade_event(option("open-1", "open", 4, price="5"))
    archive(tmp_path, "opt-book", at=TICK, raw_rows=[contract(1)])
    exact = EvaluationWindow("observation", START, TICK)
    baseline = report(writer, None, accounts=("lx",), account="lx", period=exact)
    assert baseline["period"]["valuation_end_at_ms"] == TICK
    assert val(behavior(baseline), "net_pnl") == 400

    base_obs = {
        "account": "lx",
        "broker": "futu",
        "currency": "USD",
        "kind": "stock",
        "snapshot_id": "overlap-stock",
        "revision": 1,
        "physical_account_ref": evidence_digest(["futu", "REAL", EXTERNAL]),
        "environment": "REAL",
        "source": "broker_book",
        "complete": True,
        "evidence_refs": ["obs:overlap"],
        "observed_at_ms": TICK,
        "balance_boundary": "after_events",
        "positions": [
            {"symbol": "SYNTH", "currency": "USD", "position_side": "long", "total_shares": "100", "price": "95"},
        ],
    }
    if bad_kind == "malformed_stock":
        extra = [{
            **base_obs,
            "positions": [
                {"symbol": "SYNTH", "currency": "USD", "position_side": "long", "total_shares": "bad-qty", "price": "95"},
            ],
        }]
    else:
        extra = [
            base_obs,
            {
                **base_obs,
                "positions": [
                    {"symbol": "SYNTH", "currency": "USD", "position_side": "long", "total_shares": "100", "price": "99"},
                ],
            },
        ]
    facts = {"schema_version": "performance_evaluation_evidence.v1", "custody_observations": extra}
    blocked = report(writer, facts, accounts=("lx",), account="lx", period=exact)
    assert blocked["period"]["valuation_end_at_ms"] == TICK
    assert behavior(blocked)["net_pnl"]["value"] is None
    assert "book_mark_at_cutoff_missing" in behavior(blocked)["net_pnl"]["missing_reasons"]
