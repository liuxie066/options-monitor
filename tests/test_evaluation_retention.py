"""Exercise the production preparation and receipt path with no provider or scheduler."""
import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys

import pytest

from src.adapters.futu import portfolio_context as futu_portfolio_context
from src.application import current_fx_run, portfolio_context_service
from src.application import prepared_portfolio_context as portfolio, tick_account_execution as tick
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.performance import evaluation_archive, evaluation_retention
from src.application.performance import query_http
from src.application.agent_tools import positions
from src.interfaces.cli import option_performance as cli
from src.interfaces.cli.main import parse_args
from test_evaluation_archive import EXTERNAL, NOW, TICK, archive, contract, evaluate, runtime
from test_evaluation_dispatch import call_bot
from test_evaluation_inventory_proof import direct_sale, settlement
from test_evaluation_phase1 import BATCH, DAY, END, SCOPE, START, option, val
from test_performance_query_service import TOKEN, _running
from test_tick_account_execution_barrier import _outcome, _request, _seal_stub

_STOCK = {"code": "US.SYNTH", "currency": "USD", "qty": 110, "nominal_price": 94,
          "market_val": 10340, "sec_type": "STOCK", "stock_name": "private-trade-description"}


def option_row(*, hk=False, price=1, size=1):
    # As in the normal SDK position response, contract terms need not be columns.
    return {"code": "HK.TCH261030P95000" if hk else "US.SYNTH261030P95000",
            "qty": -size, "nominal_price": price, "market_val": -size*price*(500 if hk else 100),
            "position_side": "SHORT", "currency": "HKD" if hk else "USD", "position_id": "sensitive-number"}


class _Inline:
    """Use the normal portfolio worker request and response files on a synthetic clock."""
    def __init__(self, command, **kwargs):
        self.returncode = portfolio.run_worker(Path(command[-1]))

    def poll(self):
        return self.returncode

    def wait(self, *args, **kwargs):
        return self.returncode


def _db(root):
    return SQLiteOptionPositionsRepository(root / "output_shared/state/option_positions.sqlite3")


def _collect(tmp_path, monkeypatch, rows, *, run="tick-1", at=TICK, smoke=False, amend=None,
             balance=None, balance_at=None, market="us", account="lx", external=EXTERNAL, return_events=False):
    root = tmp_path.resolve()
    config = root / f"config.{market}.json"
    if not config.exists():
        config, _ = runtime(root, monkeypatch, market)
    cfg = json.loads(config.read_text())
    calls = []

    class Gateway:
        def get_account_balance(self, *, acc_id, **kwargs):
            assert acc_id == int(external)
            if balance_at is not None:
                Time.tick = balance_at
            if balance is not None:
                assert kwargs["trd_env"] == "REAL"
                return balance(**kwargs) if callable(balance) else balance
            return [{"currency": "CNY", "cn_cash": 220000, "acc_id": acc_id}]

        def get_positions(self, *, acc_id, trd_env, **kwargs):
            assert acc_id == int(external) and trd_env == "REAL"
            Time.tick = at
            calls.append(acc_id)
            if rows is None:
                raise OSError("read failed")
            return rows

        def close(self):
            pass

    class Time(datetime):
        tick = at

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(cls.tick / 1000, tz)

    def prepare(**kwargs):
        return portfolio.prepare_portfolio_contexts(**dict(kwargs, popen_factory=_Inline, timeout_sec=8))

    def forbidden(**kwargs):
        pytest.fail("The regular tick must not request option quotes")

    monkeypatch.setattr(futu_portfolio_context, "build_ready_futu_broker_gateway", lambda **kw: Gateway())
    monkeypatch.setattr(futu_portfolio_context, "build_ready_futu_quote_gateway", forbidden)
    monkeypatch.setattr(futu_portfolio_context, "datetime", Time)
    monkeypatch.setattr(portfolio_context_service, "datetime", Time)
    if amend is not None:
        native = futu_portfolio_context.build_futu_position_snapshot

        def amended(**kw):
            return dict(native(**kw), **amend)

        monkeypatch.setattr(futu_portfolio_context, "build_futu_position_snapshot", amended)
    (root / "empty.env").write_text("")
    monkeypatch.setenv("OM_ENV_FILE", str(root / "empty.env"))
    data = root / "portfolio.runtime.json"
    if not data.exists():
        data.write_text("{}")
    monkeypatch.setenv("OM_DATA_CONFIG", str(data))
    cfg["portfolio"]["data_config"] = str(data)
    run_dir = root / "output_runs" / run
    (run_dir / "required_data").mkdir(parents=True, exist_ok=True)
    request = replace(_request(root, accounts=[account], workers=1, force=False),
                      base_cfg=cfg, cfg_path=config, smoke=smoke, run_id=run,
                      markets_to_run=[market.upper()],
                      run_dir=run_dir, shared_required=run_dir / "required_data")
    monkeypatch.setattr(tick, "prepare_portfolio_contexts", prepare)
    monkeypatch.setattr(tick, "_account_pipeline_is_required", lambda **kw: True)
    quoted = Time.now(timezone.utc).isoformat()
    monkeypatch.setattr(current_fx_run, "current_exchange_rate_snapshot", lambda **kw: {"schema_version": 2,
        "pairs": {pair: {"rate": rate, "source": "tencent_quote", "quote_at_utc": quoted, "observed_at_utc": quoted}
                  for pair, rate in (("USDCNY", 7.2), ("HKDCNY", .92))}})
    monkeypatch.setattr(tick, "_build_close_advice_barrier_plan", lambda **kw: (kw["candidate_config"], None))
    monkeypatch.setattr(tick, "prefetch_required_data", lambda **kw: {
        "global_required_data_plan": {"plan_id": "a" * 64, "symbols": []}, "symbols": [], "results": {}})
    monkeypatch.setattr(tick, "seal_required_data_snapshot", _seal_stub())
    monkeypatch.setattr(tick, "_retire_required_data_shadows_after_manifest", lambda **kw: None)
    monkeypatch.setattr(tick, "run_one_account", lambda *, request, **kw: _outcome(request.acct))
    result = tick.run_tick_account_execution(request)
    assert result.ran_pipeline_accounts == [account]
    assert len(calls) <= 1
    events = [e for e in request.runlog.events if e["step"] == "option_performance_position_evidence"]
    return events if return_events else [e["status"] for e in events]


def _state(root):
    return sorted((root / "output_accounts/lx/state/evaluation_books").glob("*/*.json"))


def _rotate(root):
    (root / "output_runs").rename(root / "rotated")


def _homes(result):
    return {h["currency"]: h["behavior"] for h in result["homepage"]}


def _fresh_query(root, market="us", account="lx"):
    env = {key: os.environ[key] for key in ("OM_RUNTIME_ROOT", "OM_ENV_FILE", "OM_DATA_CONFIG", "PYTHONPATH",
                                            "PATH", "LANG", "TMPDIR") if key in os.environ}
    env["HOME"] = str(root)
    code = """
import sys, json
from datetime import datetime

def block(event, args):
    if event == "socket.connect":
        raise RuntimeError("offline query")
sys.addaudithook(block)
from src.application.performance import query
from src.interfaces.cli import option_performance as cli
from src.interfaces.cli.main import parse_args

class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(int(sys.argv[1])/1000, tz)
query.datetime = Clock
args = parse_args(["option-performance", "report", "--config-key", sys.argv[2], "--account", sys.argv[3], "--basis", "evaluation"])
print(json.dumps(cli.handle_option_performance_command(args)))
"""
    run = subprocess.run([sys.executable, "-B", "-c", code, str(NOW), market, account], capture_output=True, text=True,
                         cwd=Path(__file__).resolve().parents[1], env=env, timeout=30)
    assert run.returncode == 0, run.stderr[-650:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_real_tick_retention_new_process_and_all_dispatch(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    hk = replace(option("h", "open", 1, symbol="00700", currency="HKD", price="4"), multiplier=500)
    writer.upsert_trade_event(hk)
    rows = [_STOCK, option_row(), option_row(hk=True)]
    assert _collect(tmp_path, monkeypatch, rows) == ["ok"]
    first = _fresh_query(tmp_path)
    assert first["quality"]["archive"]["observations"] == 2
    assert first["period"]["valuation_end_at_ms"] == TICK
    assert val(_homes(first)["USD"], "net_pnl") == 100
    assert val(_homes(first)["HKD"], "net_pnl") == 1500
    request, _ = evaluation_archive._receipt(tmp_path.resolve(), "tick-1", "lx")
    assert request["position_snapshot_input"]["scope"]["asset_types"] == ["stock"]
    assert len(request["position_snapshot_input"]["rows"]) == 1
    assert _collect(tmp_path, monkeypatch, rows) == ["ok"]  # reuses both immutable manifests
    book, = _state(tmp_path)
    assert book.stat().st_mode & 0o777 == 0o600
    assert not any(k in book.read_text() for k in (EXTERNAL, "sensitive-number", "private-trade-description",
                                                   "source_row", "cash_by_currency", "order_id", "raw_payload"))
    _rotate(tmp_path)
    before = {p: p.read_bytes() for p in _state(tmp_path)}
    assert _fresh_query(tmp_path) == first
    assert evaluate(writer, config_key="us") == first
    payload = {"config_key": "us", "account": "lx", "basis": "evaluation"}

    def verify():
        args = ["option-performance", "report", "--basis", "evaluation", "--config-key", "us", "--account", "lx"]
        assert cli.handle_option_performance_command(parse_args(args)) == first
        request = dict(payload)
        currencies = []
        for _ in range(2):
            agent = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(request)[0]
            bot, visible = call_bot(request)
            assert agent["homepage"] == bot["homepage"] == visible["homepage"]
            assert visible["quality"]["input_digest"] == first["quality"]["input_digest"]
            for currency, group in _homes(visible).items():
                currencies.append(currency)
                assert val(group, "net_pnl") == val(_homes(first)[currency], "net_pnl")
            if not visible["next_cursor"]:
                break
            request["cursor"] = visible["next_cursor"]
        assert currencies == ["HKD", "USD"] and not visible["next_cursor"]

    verify()
    server = query_http.create_performance_query_server(config_key="us", config_path=tmp_path / "config.us.json",
                                                         token=TOKEN, port=0)
    with _running(server) as url:
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        monkeypatch.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        verify()
    assert before == {p: p.read_bytes() for p in _state(tmp_path)}
    assert not (tmp_path / "output_runs").exists()


@pytest.mark.parametrize("change", [
    {"price": "ignored", "nominal_price": None}, {"market_val": 100}, {"market_val": -101},
    {"option_type": "CALL"}, {"stock_owner": "US.OTHER"}, {"options_per_contract": 150},
    {"hold_qty": -2}, {"position_side": "long"}, {"currency": "HKD"}, {"strike": "96"},
])
def test_price_must_match_row_and_ledger(tmp_path, monkeypatch, change):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    assert _collect(tmp_path, monkeypatch, [_STOCK, {**option_row(), **change}]) == ["ok"]
    _rotate(tmp_path)
    result = evaluate(writer)
    assert result["period"]["valuation_end_at_ms"] == TICK
    assert _homes(result)["USD"]["gap_counts"] == {"closing_option_price_missing": 1}


@pytest.mark.parametrize("rows", [
    None, [dict(_STOCK, acc_id="111111")], [dict(_STOCK, acc_id=EXTERNAL, account_id="111111")],
    [dict(option_row(), trd_env="SIMULATE")], [option_row(), dict(_STOCK, acc_id="111111")],
])
def test_filtered_or_failed_responses_cannot_certify_empty_books(tmp_path, monkeypatch, rows):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    assert _collect(tmp_path, monkeypatch, rows) == ["degraded"]
    assert evaluate(writer)["period"]["snapshot_status"] == "unavailable"
    _rotate(tmp_path)
    assert evaluate(writer)["period"]["snapshot_status"] == "unavailable"


def test_successful_empty_response_can_advance_but_cannot_value(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    assert _collect(tmp_path, monkeypatch, []) == ["ok"]
    _rotate(tmp_path)
    result = evaluate(writer)
    assert result["period"]["valuation_end_at_ms"] == TICK
    assert _homes(result)["USD"]["known_subtotal"]["value"] is None


@pytest.mark.parametrize("revision,withdrawn,price", [(1, False, None), (2, False, 50), (2, True, None)])
def test_equal_instant_replay_whole_generation_and_withdrawal(tmp_path, monkeypatch, revision, withdrawn, price):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    assert _collect(tmp_path, monkeypatch, [_STOCK, option_row()], run="original") == ["ok"]
    verdict = _collect(tmp_path, monkeypatch, [_STOCK, option_row(price=1.5)], run="change",
                       amend=dict(revision=revision, withdrawn=withdrawn))
    assert verdict == (["degraded"] if withdrawn else ["ok"])
    result = evaluate(writer)
    _rotate(tmp_path)
    after = evaluate(writer)
    assert after["quality"]["input_digest"] == result["quality"]["input_digest"]
    assert after["period"]["snapshot_status"] == ("unavailable" if withdrawn else "matched")
    amount = _homes(after)["USD"]["known_subtotal"]["value"]
    assert (amount is None) if price is None else (float(amount) == price)


def test_smoke_or_write_failure_never_changes_account_pipeline(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    assert _collect(tmp_path, monkeypatch, [option_row()], smoke=True) == []
    assert not _state(tmp_path)

    def full(**kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(evaluation_retention, "atomic_replace_bytes", full)
    assert _collect(tmp_path, monkeypatch, [option_row()], run="full") == ["degraded"]
    assert not _state(tmp_path)


def test_retained_previous_year_balance_and_partial_close_in_new_process(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", -3, contracts=2, price="5"))
    writer.upsert_trade_event(option("c", "close", 3, price="1", target="p"))
    assert _collect(tmp_path, monkeypatch, [option_row(price=3, size=2)], run="prev", at=START-1) == ["ok"]
    assert _collect(tmp_path, monkeypatch, [option_row(price=1.5)], run="current") == ["ok"]
    _rotate(tmp_path)
    result = _fresh_query(tmp_path)
    home = _homes(result)["USD"]
    assert result["period"]["valuation_open_at_ms"] == START-1
    assert val(home, "net_pnl") == 350  # 2 at 3 less a close at 1 and remaining liability at 1.5
    assert val(home["by_opening"]["carry_in"], "net_pnl") == 350
    assert home["open_contracts"] == 1 and not home["by_opening"]["new"]["lots"]


def test_partial_assignment_sale_and_income_use_the_same_retained_instant(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("put", "open", 2, contracts=2, price="2"))
    writer.upsert_trade_event(option("assignment", "assignment", 10, target="put", settlement=settlement("buy")))
    writer.upsert_assigned_stock_event(direct_sale(22, shares=40, target_stock_lot_id=BATCH))
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": "put",
                                           "delivery_shares_per_contract": 100}],
             "corporate_actions_and_income": [
                 {**SCOPE, "kind": "coverage", "all_stock_lots": True, "covered_kinds": ["dividend"],
                  "status": "completeness_proven", "start_at_ms": START-1, "end_exclusive_at_ms": END},
                 {**SCOPE, "kind": "dividend_entitlement", "stock_lot_id": BATCH, "entitlement_id": "d1",
                  "at_ms": START+15*DAY, "net_amount_verified": True, "net_amount": "23"},
                 {**SCOPE, "kind": "dividend_payment", "stock_lot_id": BATCH, "entitlement_id": "d1",
                  "at_ms": START+26*DAY, "net_amount_verified": True, "net_amount": "23"}]}
    rows = [option_row(), dict(_STOCK, qty=60, market_val=5640)]
    assert _collect(tmp_path, monkeypatch, rows) == ["ok"]
    _rotate(tmp_path)
    evidence = tmp_path / "rights.json"
    evidence.write_text(json.dumps(facts))
    args = parse_args(["option-performance", "report", "--basis", "evaluation", "--config-key", "us",
                       "--account", "lx", "--evidence-file", str(evidence)])
    result = cli.handle_option_performance_command(args)
    home = _homes(result)["USD"]
    assert home["open_contracts"] == 1 and result["period"]["valuation_end_at_ms"] == TICK
    # One Put assigned, one still open. The sale realizes 160 and the retained 60 shares lose 60.
    assert {k: val(v, "net_pnl") for k, v in home["components"].items()} == {
        "option": 300, "stock": 100, "dividend": 23}
    assert val(home["by_opening"]["new"], "net_pnl") == val(home, "net_pnl") == 423
    facts["corporate_actions_and_income"].pop(0)
    evidence.write_text(json.dumps(facts))
    incomplete = _homes(cli.handle_option_performance_command(args))["USD"]
    assert val(incomplete, "known_subtotal") == 400 and incomplete["net_pnl"]["value"] is None
    assert incomplete["gap_counts"] == {"stock_dividend_completeness_unproven": 1}


def test_retained_invalid_correction_blocks_stale_generation(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    assert _collect(tmp_path, monkeypatch, [option_row()]) == ["ok"]
    assert _collect(tmp_path, monkeypatch, [option_row(price=1.5)], run="new", amend={"revision": 2}) == ["ok"]
    _rotate(tmp_path)
    assert val(_homes(evaluate(writer))["USD"], "net_pnl") == 50
    corrected, = [p for p in _state(tmp_path) if json.loads(p.read_bytes())["revision"] == 2]
    corrected.write_bytes(b"{}")
    result = _fresh_query(tmp_path)
    assert result["quality"]["archive"]["rejected"]["retained_book_unverified"] == 1
    assert result["period"]["snapshot_status"] == "unavailable"
    assert _homes(result)["USD"]["known_subtotal"]["value"] is None


def test_legacy_rows_need_explicit_account_even_if_the_configuration_matches(tmp_path, monkeypatch):
    runtime(tmp_path, monkeypatch)
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    archive(tmp_path, raw_rows=[_STOCK])
    assert evaluate(writer)["period"]["snapshot_status"] == "unavailable"
    assert not _state(tmp_path)


def test_equal_stock_book_does_not_hide_a_missing_option_in_another_response(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("put", "open", 2, contracts=2, price="2"))
    writer.upsert_trade_event(option("assignment", "assignment", 10, target="put", settlement=settlement("buy")))
    assert _collect(tmp_path, monkeypatch, [_STOCK, option_row()]) == ["ok"]
    assert _collect(tmp_path, monkeypatch, [_STOCK], run="other") == ["ok"]
    _rotate(tmp_path)
    assert len(_state(tmp_path)) == 2
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "settlement_confirmations": [{**SCOPE, "kind": "contract_terms", "source_trade_event_id": "put",
                                           "delivery_shares_per_contract": 100}]}
    result = evaluate(writer, facts=facts)
    assert result["period"]["valuation_end_at_ms"] == TICK
    home = _homes(result)["USD"]
    assert val(home["components"]["stock"], "net_pnl") == -100
    assert home["components"]["option"]["net_pnl"]["value"] is None
    assert home["gap_counts"]["closing_option_price_missing"] == 1


@pytest.mark.parametrize("cn_currency", ["CNY", "CNH", None])
def test_cn_a_share_holdings_preserve_hk_us_archive_and_resources_across_rotation(tmp_path, monkeypatch, cn_currency):
    from test_evaluation_resource_observations import configure, funds, lots as collateral, resources

    cfg_path, _ = runtime(tmp_path, monkeypatch, "us")
    configure(cfg_path, "SYNTH", True)
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    hk = replace(option("h", "open", 1, symbol="00700", currency="HKD", price="4"), multiplier=500)
    writer.upsert_trade_event(hk)
    cn_stock = {"code": "SH.600519", "qty": 100, "nominal_price": 1500, "market_val": 150000, "sec_type": "STOCK"}
    if cn_currency is not None:
        cn_stock["currency"] = cn_currency
    hk_stock = {"code": "HK.00700", "currency": "HKD", "qty": 500, "nominal_price": 90,
                "market_val": 45000, "can_sell_qty": 500, "sec_type": "STOCK"}
    rows = [dict(_STOCK, can_sell_qty=100), hk_stock, cn_stock, option_row(), option_row(hk=True)]
    events = _collect(tmp_path, monkeypatch, rows, balance=[funds()], balance_at=TICK - 1, return_events=True)
    assert len(events) == 1
    assert events[0]["status"] == "ok"
    assert events[0]["data"] == {"account": "lx"}
    book_path, = _state(tmp_path)
    saved = json.loads(book_path.read_bytes())
    assert len(saved["observations"]) == 2
    assert all(obs["excluded_markets"] == ["CN"] for obs in saved["observations"])
    assert {obs["currency"] for obs in saved["observations"]} == {"HKD", "USD"}
    before = evaluate(writer, config_key="us")
    assert before["quality"]["archive"]["status"] == "received"
    assert before["quality"]["archive"]["observations"] == 2
    assert before["quality"]["archive"]["excluded_markets"] == ["CN"]
    assert before["period"]["valuation_end_at_ms"] == TICK
    assert val(_homes(before)["USD"], "net_pnl") == 100
    assert val(_homes(before)["HKD"], "net_pnl") == 1500
    pts = resources(before)
    assert pts["USD", None]["last_observed_at_ms"] == TICK - 1
    assert pts["USD", "SYNTH"]["cc_enabled"] is True
    assert pts["USD", "SYNTH"]["sellable_count"] == 1
    assert pts["HKD", "0700.HK"]["sellable_count"] == 1
    assert collateral(before)["p"]["lifetime"] == "insufficient_observed"
    _rotate(tmp_path)
    after = _fresh_query(tmp_path)
    assert after == before


def test_pure_hk_us_archive_omits_excluded_markets_key(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    assert _collect(tmp_path, monkeypatch, [_STOCK, option_row()]) == ["ok"]
    book_path, = _state(tmp_path)
    saved = json.loads(book_path.read_bytes())
    assert all("excluded_markets" not in obs for obs in saved["observations"])
    result = evaluate(writer)
    assert "excluded_markets" not in result["quality"]["archive"]


@pytest.mark.parametrize("bad_cn", [
    {"code": "SH.600519", "currency": "CNY", "qty": 100, "acc_id": "111111", "sec_type": "STOCK"},
    {"code": "SH.600519", "currency": "CNY", "qty": 100, "trd_env": "SIMULATE", "sec_type": "STOCK"},
    {"code": "SH.600519", "currency": "CNY", "qty": 100, "trdEnv": "SIMULATE", "sec_type": "STOCK"},
    {"code": "SH.600519", "currency": "CNY", "qty": 100, "trade_env": "SIMULATE", "sec_type": "STOCK"},
    {"code": "SH.600519", "currency": "CNY", "qty": 100, "tradeEnv": "SIMULATE", "sec_type": "STOCK"},
])
def test_cn_row_owner_or_environment_mismatch_degrades_book(tmp_path, monkeypatch, bad_cn):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    assert _collect(tmp_path, monkeypatch, [_STOCK, option_row(), bad_cn]) == ["degraded"]
    assert evaluate(writer)["period"]["snapshot_status"] == "unavailable"


@pytest.mark.parametrize("bad_at", [None, 0, -1, True, False, 10**16, "123"])
def test_retain_generation_rejects_malformed_timestamp_without_writing_orphan(tmp_path, bad_at):
    phys = "a" * 64
    with pytest.raises(ValueError, match="observed_at_ms"):
        evaluation_retention.retain_generation(tmp_path, "lx", phys, "snap-1", bad_at, 1, None)
    assert not _state(tmp_path)


@pytest.mark.parametrize("bad_identity", ["", "   ", None, 123])
def test_retain_generation_rejects_invalid_identity_without_writing_orphan(tmp_path, bad_identity):
    phys = "a" * 64
    with pytest.raises(ValueError, match="snapshot_identity"):
        evaluation_retention.retain_generation(tmp_path, "lx", phys, bad_identity, TICK, 1, None)
    assert not _state(tmp_path)


def test_tick_position_evidence_logs_account_and_sanitized_error_type_on_failure_and_malformed_ts(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))

    def full(**kwargs):
        raise OSError(f"disk full at /secret/path/{EXTERNAL}")

    monkeypatch.setattr(evaluation_retention, "atomic_replace_bytes", full)
    events = _collect(tmp_path, monkeypatch, [option_row()], run="disk-full", return_events=True)
    assert len(events) == 1
    assert events[0]["status"] == "degraded"
    assert events[0]["data"] == {"account": "lx", "error_type": "OSError"}
    assert EXTERNAL not in json.dumps(events) and "/secret/path" not in json.dumps(events)
    assert not _state(tmp_path)

    monkeypatch.undo()
    bad_ts_events = _collect(tmp_path, monkeypatch, [option_row()], run="bad-ts",
                             amend={"observed_at_utc": "not-a-timestamp"}, return_events=True)
    assert len(bad_ts_events) == 1
    assert bad_ts_events[0]["status"] == "degraded"
    assert bad_ts_events[0]["data"] == {"account": "lx", "error_type": "ValueError"}
    assert not _state(tmp_path)


def test_out_of_range_revision_writes_readable_zero_tombstone_and_degrades_tick(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("p", "open", 0, price="2"))
    events = _collect(tmp_path, monkeypatch, [_STOCK, option_row()], run="big-rev",
                      amend={"revision": 10**16}, return_events=True)
    assert len(events) == 1
    assert events[0]["status"] == "degraded"
    assert events[0]["data"] == {"account": "lx"}
    book_path, = _state(tmp_path)
    assert evaluation_retention._NAME.fullmatch(book_path.name)
    saved = json.loads(book_path.read_bytes())
    assert saved["revision"] == 0 and saved["observations"] is None
    _rotate(tmp_path)
    assert evaluate(writer)["period"]["snapshot_status"] == "unavailable"
