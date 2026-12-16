"""Synthetic normal tick -> sealed preparation -> durable book -> public evaluation."""
from dataclasses import replace
import json

import pytest

from domain.domain.performance.evaluation_window import EvaluationWindow
from src.application.futu_position_book import evidence_digest
from src.application.performance.evaluation_collateral import SHORT, SUFFICIENT, UNKNOWN
from test_evaluation_archive import EXTERNAL, TICK, evaluate, runtime
from test_evaluation_behavior import BOOK
from test_evaluation_collateral import cash, lock, stock
from test_evaluation_cutoff import ROLLING, book
from test_evaluation_phase1 import DAY, START, WINDOW, option, report, val
from test_evaluation_retention import _collect, _db, _fresh_query, _homes, _rotate, _state, _STOCK, option_row

PHYSICAL = evidence_digest(["futu", "REAL", EXTERNAL])


def funds(amount=100, **edits):
    return {"currency": "CNY", "cn_cash": 260000, "us_cash": amount, "hk_cash": 2000,
            "frozen_cash": 0, "acc_id": EXTERNAL, "net_cash_power": 350000, **edits}


def lots(data):
    return {r["open_event_id"]: r for r in data["analysis"]["collateral"]["lots"]}


def resources(data):
    return {(r["currency"], r["symbol"]): r for r in data["analysis"]["capital"]["resource_observations"]}


def put(root):
    writer = _db(root)
    writer.upsert_trade_event(option("p", "open", 1, price="2"))
    return writer


def configure(path, symbol, enabled, **changes):
    data = json.loads(path.read_bytes())
    item = data["symbols"][0]
    item.update(symbol=symbol, sell_call={"enabled": enabled})
    item.update(changes)
    path.write_text(json.dumps(data))


@pytest.mark.parametrize("market,symbol,currency,size", [("us", "SYNTH", "USD", 100), ("hk", "00700", "HKD", 500)])
def test_both_clocks_live_preparation_rotation_restart_and_exact_edges(tmp_path, monkeypatch, market, symbol, currency, size):
    cfg, _ = runtime(tmp_path, monkeypatch, market)
    configure(cfg, symbol, True)
    writer = _db(tmp_path)
    for key, kind in (("p", "put"), ("c", "call")):
        writer.upsert_trade_event(replace(option(key, "open", 1, symbol=symbol, option_type=kind,
                                                 currency=currency, price="2"), multiplier=size))
    row = dict(_STOCK, currency=currency, code=f"{market.upper()}.{symbol}", qty=size-1,
               market_val=94*(size-1), can_sell_qty=0)
    prices = [row, option_row(hk=market == "hk")]
    calls = []

    def balances(**kwargs):
        calls.append(kwargs["refresh_cache"])
        return [funds()]

    def run():
        return _collect(tmp_path, monkeypatch, prices, balance=balances, balance_at=TICK-1, market=market)

    assert run() == ["ok"]
    assert run() == ["ok"]
    assert calls == [True]  # immutable replay does not query the gateway again
    path, = _state(tmp_path)
    saved = path.read_bytes()
    assert not any(key in saved.decode() for key in (EXTERNAL, "cn_cash", "net_cash_power", "acc_id",
                                                      "raw_payload", "order_id", "cash_source_rows"))
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(saved) < 4096

    def edges():
        def at(t, *, kind="observation"):
            return evaluate(writer, period=EvaluationWindow(kind, START-1, t), config_key=market)
        assert not resources(at(TICK-2)) and not resources(at(TICK-1, kind="statement"))
        early = at(TICK-1)
        assert set(resources(early)) == {(currency, None)}
        assert lots(early)["p"]["lifetime"] == SHORT
        assert lots(early)["c"]["observation_count"] == 0
        assert _homes(early)[currency]["known_subtotal"]["value"] is None
        assert early["quality"]["archive"]["observations"] == 0
        assert not early["accounting"]["equity"]["accounts"]
        assert resources(at(TICK, kind="statement")) == resources(early)
        result = at(TICK)
        assert list(resources(result)) == [(currency, None), (currency, "SYNTH" if market == "us" else "0700.HK")]
        cash_point, shares = resources(result).values()
        assert cash_point["last_observed_at_ms"] == TICK - 1
        assert shares["cc_observed_at_ms"] == TICK and shares["cc_enabled"] is True
        assert shares["sellable_count"] == shares["cc_enabled_count"] == 1
        assert all((r["opening"], r["lifetime"], r["insufficient_count"]) == (UNKNOWN, SHORT, 1)
                   for r in lots(result).values())
        assert val(_homes(result)[currency], "known_subtotal") == size
        return early, result

    before = edges()
    fresh = _fresh_query(tmp_path, market)
    assert fresh["period"]["valuation_end_at_ms"] == TICK
    configure(cfg, symbol, False)  # reading current configuration cannot rewrite the old observation
    _rotate(tmp_path)
    assert edges() == before
    assert _fresh_query(tmp_path, market) == fresh
    assert path.read_bytes() == saved


@pytest.mark.parametrize("ceiling,status", [(0, SHORT), ("100", SHORT), (9499.99, SHORT), (9500, UNKNOWN), (10000, UNKNOWN)])
def test_ceiling_is_never_proof_of_free_funds_or_of_strategy_capital(tmp_path, monkeypatch, ceiling, status):
    writer = put(tmp_path)
    assert _collect(tmp_path, monkeypatch, [option_row()], balance=[funds(ceiling)],
                    balance_at=START + DAY, at=START + DAY + 1) == ["ok"]
    result = evaluate(writer)
    row = lots(result)["p"]
    assert row["opening"] == row["lifetime"] == status
    assert row["observation_count"] == 1
    assert val(_homes(result)["USD"], "net_pnl") == 100
    home, = result["homepage"]
    assert home["capital_efficiency"]["allocated_return"]["value"] is None
    assert home["risk"]["sharpe"]["value"] is None


@pytest.mark.parametrize("rows", [
    [funds(frozen_cash=1)], [funds(frozen_cash=None)], [funds(account_id="999")],
    [funds(trade_env="SIMULATE")], [funds(), funds(acc_id="999")], [funds(), funds()],
    [funds(), funds(trd_env="SIMULATE")], [funds(currency="USD", pending_asset=2)],
    [funds(currency="USD", fund_assets=50)], [funds(us_cash=None)],
    [funds(observed_at_utc="2026-01-29T16:00:00.692Z")],
])
def test_unusable_balance_is_a_gap_without_poisoning_the_option_book(tmp_path, monkeypatch, rows):
    writer = put(tmp_path)
    assert _collect(tmp_path, monkeypatch, [option_row()], balance=rows) == ["ok"]
    _rotate(tmp_path)
    result = evaluate(writer)
    assert lots(result)["p"]["observation_count"] == 0
    assert lots(result)["p"]["lifetime"] == UNKNOWN
    assert resources(result)["USD", None]["missing"]
    assert val(_homes(result)["USD"], "known_subtotal") == 100


@pytest.mark.parametrize("market,ccy,alias,extra,expected", [
    ("us", "CNY", "currency_code", "USD", UNKNOWN),
    ("us", "USD", "cash_currency", "CNY", UNKNOWN),
    ("us", "CNY", "ccy", "US$", UNKNOWN),
    ("hk", "CNY", "cash_currency", "HK$", UNKNOWN),
    ("hk", "HKD", "ccy", "CNH", UNKNOWN),
    ("us", "CNY", "currency_code", "RMB", SHORT),
    ("hk", "CNY", "ccy", "CNH", SHORT),
    ("us", "CNY", "currency_code", "HKD", SHORT),
])
def test_fund_currency_conflict_only_blocks_affected_ceiling(tmp_path, monkeypatch, market, ccy, alias, extra, expected):
    hk = market == "hk"
    currency = "HKD" if hk else "USD"
    size = 500 if hk else 100
    writer = _db(tmp_path)
    writer.upsert_trade_event(replace(option("p", "open", 1, symbol="00700" if hk else "SYNTH",
                                             currency=currency, price="2"), multiplier=size))
    balance = [funds(currency=ccy, fund_assets=10000, **{alias: extra})]
    _collect(tmp_path, monkeypatch, [option_row(hk=hk)], market=market, balance=balance)
    data = evaluate(writer, config_key=market)
    _rotate(tmp_path)
    assert data == evaluate(writer, config_key=market)
    assert lots(data)["p"]["lifetime"] == expected
    point = resources(data)[currency, None]
    assert point["observation_count"] == int(expected == SHORT)
    if expected == UNKNOWN:
        assert point["missing"] == {"native_cash_adjusted_or_conflicting": 1}
    assert val(_homes(data)[currency], "net_pnl") == size


@pytest.mark.parametrize("key", ["acc_id", "account_id", "trd_env", "tradeEnv"])
@pytest.mark.parametrize("value", ["null", "NA", "literal"])
def test_empty_balance_echo_is_distinct_from_literal_none(tmp_path, monkeypatch, key, value):
    import pandas as pd

    writer = put(tmp_path)
    row = funds(**{key: {"null": None, "NA": pd.NA, "literal": "None"}[value]})
    _collect(tmp_path, monkeypatch, [option_row()], balance=pd.DataFrame([row]))
    _rotate(tmp_path)
    data = evaluate(writer)
    accepted = value != "literal"
    assert lots(data)["p"]["lifetime"] == (SHORT if accepted else UNKNOWN)
    assert resources(data)["USD", None]["observation_count"] == int(accepted)
    assert val(_homes(data)["USD"], "net_pnl") == 100


def scoped(writer, observations, *, period=WINDOW, physical=PHYSICAL, extra=()):
    facts = {"schema_version": "performance_evaluation_evidence.v1",
             "physical_account_bindings": [dict(BOOK, physical_account_ref=physical), *extra]}
    if observations is not None:
        facts["custody_observations"] = [dict(r, physical_account_ref=physical) for r in observations]
    return report(writer, facts, account="lx", period=period)


@pytest.mark.parametrize("ceiling,verdict", [(10000, SUFFICIENT), (100, UNKNOWN), (12000, UNKNOWN)])
def test_broker_ceiling_does_not_replace_a_continuous_operator_proof(tmp_path, monkeypatch, ceiling, verdict):
    writer = put(tmp_path)
    _collect(tmp_path, monkeypatch, [option_row()], balance=[funds(ceiling)])
    proof = cash(1, 10000, 10000, continuous_verified=True, valid_until_ms=WINDOW.effective_end_exclusive_at_ms)
    data = scoped(writer, [proof, proof])
    row = lots(data)["p"]
    assert row["opening"] == SUFFICIENT and row["lifetime"] == verdict
    assert row["observation_count"] == 2 and not row["insufficient_count"]
    assert ("collateral_evidence_conflict_or_unverified" in row["reasons"]) == (verdict == UNKNOWN)
    if verdict == UNKNOWN:
        assert lots(scoped(writer, [proof, cash(6, 10, 10)]))["p"]["lifetime"] == UNKNOWN
        proof = cash(2, 10000, 10000, continuous_verified=True, valid_until_ms=WINDOW.effective_end_exclusive_at_ms)
        assert lots(scoped(writer, [proof, cash(1, 10, 10)]))["p"]["lifetime"] == SHORT


def test_later_observed_ceiling_does_not_backdate_a_shortage(tmp_path, monkeypatch):
    writer = put(tmp_path)
    _collect(tmp_path, monkeypatch, [option_row()], balance=[funds()])
    floor = cash(1, 0, continuous_verified=True, valid_until_ms=WINDOW.effective_end_exclusive_at_ms)
    data = scoped(writer, [floor])
    row = lots(data)["p"]
    assert (row["opening"], row["lifetime"]) == (UNKNOWN, SHORT)
    assert (row["observation_count"], row["insufficient_count"]) == (2, 1)
    assert (row["first_observed_at_ms"], row["last_observed_at_ms"]) == (START + DAY, TICK)


def test_terms_file_does_not_authorize_collateral_from_automatic_valuation(tmp_path, monkeypatch):
    from test_evaluation_phase1 import SCOPE
    from test_evaluation_pool_dispatch import _cli

    put(tmp_path)
    _collect(tmp_path, monkeypatch, [option_row()], balance=[funds()], balance_at=TICK-1)
    path = tmp_path / "terms.json"
    path.write_text(json.dumps({
        "schema_version": "performance_evaluation_evidence.v1",
        "settlement_confirmations": [dict(SCOPE, kind="contract_terms", source_trade_event_id="p",
                                          delivery_shares_per_contract=100)],
    }))
    args = ["--config-key", "us", "--account", "lx", "--basis", "evaluation"]

    def check():
        for window in (["--window-kind", "observation", "--start-at-ms", str(START-1),
                        "--end-at-ms", str(TICK-1)], []):
            automatic = _cli(args + window)
            limited = _cli([*args, "--evidence-file", str(path), *window])
            assert lots(automatic)["p"]["lifetime"] == SHORT
            assert not resources(limited) and lots(limited)["p"]["lifetime"] == UNKNOWN
            assert limited["quality"]["archive"] == automatic["quality"]["archive"]
            if window:
                assert not limited["quality"]["archive"]["observations"]
            else:
                assert limited["period"]["valuation_end_at_ms"] == TICK
                assert val(_homes(limited)["USD"], "net_pnl") == 100
            yield limited

    before = list(check())
    _rotate(tmp_path)
    assert list(check()) == before


def test_bound_valuations_have_priority_and_cannot_authorize_native_data(tmp_path, monkeypatch):
    writer = put(tmp_path)
    _collect(tmp_path, monkeypatch, [option_row()], balance=[funds()])
    for rows in ([], None):
        data = scoped(writer, rows, period=ROLLING)
        assert data["quality"]["archive"]["status"] == "operator_bound"
        assert data["period"]["snapshot_status"] == "unavailable"
        assert lots(data)["p"]["lifetime"] == SHORT
        assert _homes(data)["USD"]["known_subtotal"]["value"] is None
    earlier = scoped(writer, [book(TICK - 1)], period=ROLLING)
    assert earlier["period"]["valuation_end_at_ms"] == TICK - 1
    assert not lots(earlier)["p"]["observation_count"]
    assert not resources(earlier)
    for data in (scoped(writer, [], physical="different"),
                 scoped(writer, [], extra=[dict(BOOK, account="other", physical_account_ref=PHYSICAL)])):
        assert not resources(data)
        assert not lots(data)["p"]["observation_count"]
    forged = book(TICK-2, _native_futu=True, resources={"cash": {"at_ms": TICK-2, "ceiling": 0}})
    assert not lots(scoped(writer, [forged], period=ROLLING))["p"]["observation_count"]


def test_sellable_zero_is_not_a_shortage_or_a_dedicated_lock(tmp_path, monkeypatch):
    writer = _db(tmp_path)
    writer.upsert_trade_event(option("c", "open", 1, option_type="call"))
    _collect(tmp_path, monkeypatch, [dict(_STOCK, qty=100, market_val=9400, can_sell_qty=0)])
    assert lots(evaluate(writer))["c"]["lifetime"] == UNKNOWN
    proof = dict(stock(1, 0, 100, reservations=[lock("c", 100)]), continuous_verified=True,
                 valid_until_ms=WINDOW.effective_end_exclusive_at_ms)
    assert lots(scoped(writer, [proof]))["c"]["lifetime"] == SUFFICIENT


@pytest.mark.parametrize("revision,removed,expected", [
    (1, False, UNKNOWN), (2, False, UNKNOWN), (2, True, UNKNOWN),
])
def test_corrections_seen_even_when_only_the_earlier_component_is_in_range(tmp_path, monkeypatch, revision, removed, expected):
    writer = put(tmp_path)
    period = EvaluationWindow("observation", START-1, TICK-1)
    assert _collect(tmp_path, monkeypatch, [option_row()], balance=[funds()], balance_at=TICK-1) == ["ok"]
    original = evaluate(writer, period=period)
    assert lots(original)["p"]["lifetime"] == SHORT
    # The higher edition can lack a balance stamp in the selected window.
    new_at = TICK-1 if revision == 1 else TICK
    status = _collect(tmp_path, monkeypatch, [option_row()], run="second", balance=[funds(10000)], balance_at=new_at,
                      amend={"revision": revision, "withdrawn": removed})
    assert status == (["degraded"] if removed else ["ok"])
    early, whole = evaluate(writer, period=period), evaluate(writer)
    assert lots(early)["p"]["lifetime"] == expected
    assert lots(early)["p"]["observation_count"] == int(revision == 1)
    if revision == 1:
        assert resources(early)["USD", None]["missing"] == {"resource_total_conflict": 1}
        assert "collateral_evidence_conflict_or_unverified" in lots(whole)["p"]["reasons"]
    else:
        assert not resources(early)
    if removed:
        assert not resources(whole)
        assert whole["period"]["snapshot_status"] == "unavailable"
    else:
        assert val(_homes(whole)["USD"], "net_pnl") == 100
    _rotate(tmp_path)
    assert evaluate(writer, period=period) == early
    assert evaluate(writer) == whole


def test_removed_or_corrupt_new_cash_observation_never_falls_back(tmp_path, monkeypatch):
    writer = put(tmp_path)
    period = EvaluationWindow("observation", START-1, TICK-1)
    _collect(tmp_path, monkeypatch, [option_row()], balance=[funds()], balance_at=TICK-1)
    _collect(tmp_path, monkeypatch, [option_row()], run="second", amend={"revision": 2})
    _rotate(tmp_path)
    assert not resources(evaluate(writer, period=period))
    assert not lots(evaluate(writer))["p"]["observation_count"]
    corrected, = [p for p in _state(tmp_path) if json.loads(p.read_bytes())["revision"] == 2]
    corrected.write_bytes(b"{}")
    row = evaluate(writer, period=period)
    assert row["quality"]["archive"]["rejected"]["retained_book_unverified"] == 1
    assert not resources(row)


def test_observed_switch_changes_are_points_and_never_inferred_intervals(tmp_path, monkeypatch):
    path, _ = runtime(tmp_path, monkeypatch)
    writer = put(tmp_path)
    rows = [option_row(), dict(_STOCK, can_sell_qty=0, sellable_qty=100)]
    for n, enabled in enumerate((True, False, False, True)):
        configure(path, "SYNTH", enabled)
        _collect(tmp_path, monkeypatch, rows, at=TICK-3+n, run=f"switch-{n}", balance=[funds(10000)])
    _rotate(tmp_path)
    data = _fresh_query(tmp_path)
    row = resources(data)["USD", "SYNTH"]
    assert row["sellable_count"] == 0 and row["missing"] == {"sellable_unverified": 4}
    assert row["observation_count"] == row["cc_enabled_count"] == 4
    assert row["cc_enabled"] is True and row["observed_changes"] == 2
    assert data["homepage"][0]["capital_efficiency"]["allocated_return"]["value"] is None
    assert val(_homes(data)["USD"], "net_pnl") == 100
    middle = evaluate(writer, period=EvaluationWindow("observation", START-1, TICK-1))
    assert resources(middle)["USD", "SYNTH"]["cc_enabled"] is False
    assert resources(middle)["USD", "SYNTH"]["observed_changes"] == 1
    assert lots(middle)["p"]["lifetime"] == UNKNOWN


def test_same_point_independent_components_are_not_resolved_by_input_order(tmp_path, monkeypatch):
    path, _ = runtime(tmp_path, monkeypatch)
    writer = put(tmp_path)
    writer.upsert_trade_event(option("c", "open", 1, option_type="call", contracts=2))
    for tick, state in (("a", True), ("b", False)):
        configure(path, "SYNTH", state)
        _collect(tmp_path, monkeypatch, [option_row(), dict(_STOCK, can_sell_qty=100*int(state))],
                 balance=[funds()], run=tick)
    r = evaluate(writer)
    assert lots(r)["p"]["insufficient_count"] == lots(r)["c"]["insufficient_count"] == 1
    shares = resources(r)["USD", "SYNTH"]
    assert shares["observation_count"] == 1 and not shares["sellable_count"] and not shares["cc_enabled_count"]
    assert shares["missing"] == {"sellable_conflict": 1, "cc_enabled_conflict": 1}
    assert val(_homes(r)["USD"], "known_subtotal") == 100
    _rotate(tmp_path)
    assert evaluate(writer) == r


@pytest.mark.parametrize("middle", [(100, 50), (50, 100), (100, 100)])
def test_disputed_total_preserves_independent_cc_and_sellable_points(tmp_path, monkeypatch, middle):
    path, _ = runtime(tmp_path, monkeypatch)
    writer = put(tmp_path)
    writer.upsert_trade_event(option("c", "open", 1, option_type="call"))
    for i, (offset, qty) in enumerate(((-1, 100), (0, middle[0]), (0, middle[1]), (1, 100))):
        configure(path, "SYNTH", offset == 0)
        stock_row = dict(_STOCK, qty=qty, market_val=94*qty, can_sell_qty=0)
        _collect(tmp_path, monkeypatch, [option_row(), stock_row], at=TICK+offset, run=f"cc-{i}")
    data = evaluate(writer)
    _rotate(tmp_path)
    assert data == evaluate(writer)
    point = resources(data)["USD", "SYNTH"]
    conflict = middle[0] != middle[1]
    assert point["observation_count"] == 3-int(conflict)
    assert point["missing"] == ({"resource_total_conflict": 1} if conflict else {})
    assert point["cc_enabled_count"] == point["sellable_count"] == 3
    assert point["observed_changes"] == 2 and point["cc_enabled"] is False
    assert lots(data)["c"]["lifetime"] == UNKNOWN
    assert val(_homes(data)["USD"], "known_subtotal") == 100


def test_smoke_and_stale_cash_do_not_supply_any_ceiling(tmp_path, monkeypatch):
    writer = put(tmp_path)
    assert _collect(tmp_path, monkeypatch, [option_row()], balance=[funds()], smoke=True) == []
    assert not resources(evaluate(writer))
    _collect(tmp_path, monkeypatch, [option_row()], run="too-old", at=TICK+1, balance_at=TICK-901000,
             balance=[funds()])
    data = evaluate(writer)
    assert not lots(data)["p"]["observation_count"]
    assert resources(data)["USD", None]["missing"] == {"balance_freshness_or_scope_unverified": 1}
    assert val(_homes(data)["USD"], "net_pnl") == 100


def test_last_adopted_response_is_authoritative_with_absent_echo(tmp_path, monkeypatch):
    from src.application import withdrawal_reserve

    calls = []

    def responses(**kwargs):
        calls.append(kwargs["refresh_cache"])
        return [dict(currency="CNY", us_cash=100 if not kwargs["refresh_cache"] else 10000,
                     frozen_cash=0, pending_asset=0)]

    def refresh(**options):
        assert options["refresh_funds"]()
        return {"status": "available", "reserved_by_currency": {}}

    writer = put(tmp_path)
    monkeypatch.setattr(withdrawal_reserve, "observe", refresh)
    assert _collect(tmp_path, monkeypatch, [option_row()], balance=responses) == ["ok"]
    assert calls == [True, False]
    _rotate(tmp_path)
    row = lots(evaluate(writer))["p"]
    assert row["lifetime"] == SHORT and row["observation_count"] == 1


def test_signed_currency_pages_across_rotation_and_a_higher_correction(tmp_path, monkeypatch):
    from src.application.agent_tools import positions
    from src.application.performance import query_http
    from test_evaluation_cutoff import control_screen
    from test_evaluation_dispatch import call_bot
    from test_evaluation_pool_dispatch import _cli
    from test_performance_query_service import TOKEN, _running

    writer = put(tmp_path)
    writer.upsert_trade_event(replace(option("hk", "open", 1, symbol="00700", currency="HKD", price="4"),
                                      multiplier=500))
    path, clock = runtime(tmp_path, monkeypatch)
    configure(path, "SYNTH", True)
    rows = [dict(_STOCK, can_sell_qty=0), option_row(), option_row(hk=True)]
    args = ["--config-key", "us", "--account", "lx"]
    bases = ("terminated", "cashflow", "opening_cohort")

    def old():
        return [_cli([*args, "--period", "ytd", "--basis", basis]) for basis in bases]

    assert _collect(tmp_path, monkeypatch, rows, balance=[funds()], balance_at=TICK-1) == ["ok"]
    # The HK market can supply HKD observations of the same owner, never another USD balance.
    runtime(tmp_path, monkeypatch, "hk")
    clock = runtime(tmp_path, monkeypatch)[1]
    assert _collect(tmp_path, monkeypatch, rows, market="hk", run="hk", balance=[funds(11000)],
                    balance_at=TICK-1) == ["ok"]
    reference = _cli([*args, "--basis", "evaluation"])
    assert {ccy: val(h, "net_pnl") for ccy, h in _homes(reference).items()} == {"HKD": 1500, "USD": 100}
    previous = old()
    assert _cli([*args, "--period", "ytd"]) == previous[0]
    digest = reference["quality"]["input_digest"]
    payload = {"config_key": "us", "account": "lx", "basis": "evaluation"}
    first, visible = call_bot(payload)
    assert first["quality"]["input_digest"] == digest
    assert visible["homepage"][0]["currency"] == "HKD"
    assert "观测不足 1" in control_screen("us").response_text
    next_request = dict(payload, cursor=visible["next_cursor"])
    assert next_request["cursor"]
    _rotate(tmp_path)
    clock.tick += 8500

    def verify():
        agent = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(next_request)[0]
        second, shown = call_bot(next_request)
        assert agent["homepage"] == second["homepage"] == shown["homepage"]
        assert not shown["next_cursor"]
        for item in (first, second):
            assert item["quality"]["input_digest"] == digest
            assert item["period"]["valuation_end_at_ms"] == TICK
            risk = item["homepage"][0]["risk"]["collateral"]
            assert risk["lifetime"][SHORT] == 1 and risk["first_observed_at_ms"] == TICK-1
        assert shown["homepage"][0]["currency"] == "USD"
        risk = call_bot(dict(payload, eval_view="collateral"))[1]
        assert [(r["currency"], r["insufficient_count"]) for r in risk["rows"]] == [("HKD", 1), ("USD", 1)]
        for view in ("capital", "strategy"):
            result = call_bot(dict(payload, eval_view=view))[1]
            assert result["quality"]["input_digest"] == digest
        assert not any(t in json.dumps(risk) for t in (EXTERNAL, "physical_account_ref", "ceiling", "cash_source"))

    verify()
    server = query_http.create_performance_query_server(config_key="us", config_path=path, token=TOKEN, port=0)
    with _running(server) as url, monkeypatch.context() as remote:
        remote.setenv("OM_PERFORMANCE_SERVICE_URL", url)
        remote.setenv("OM_PERFORMANCE_SERVICE_TOKEN", TOKEN)
        verify()
    clock.tick -= 8500
    assert old() == previous
    assert _collect(tmp_path, monkeypatch, rows, balance=[funds(10000)], balance_at=TICK-1,
                    run="corrected", amend={"revision": 2}) == ["ok"]
    revised = evaluate(writer)
    assert revised["quality"]["input_digest"] != digest
    assert lots(revised)["p"]["lifetime"] == UNKNOWN
    assert _homes(revised) == _homes(reference)
    from src.application.agent_tool_contracts import AgentToolError

    with pytest.raises(AgentToolError):
        positions.OPTION_PERFORMANCE_REPORT_TOOL.call(next_request)


@pytest.mark.parametrize("kind,side", [("put", "buy"), ("call", "sell")])
def test_carried_obligation_is_released_on_the_delayed_settlement(tmp_path, monkeypatch, kind, side):
    from test_evaluation_inventory_proof import settlement

    writer = _db(tmp_path)
    delivery = START + DAY
    terms = dict(option_type=kind, strike="95" if kind == "put" else "100")
    writer.upsert_trade_event(option("carry", "open", -5, **terms))
    writer.upsert_trade_event(option("assign", "assignment", -2, target="carry",
                                     settlement=dict(settlement(side), trade_time_ms=delivery), **terms))
    for n, stamp in enumerate((delivery-1, delivery)):
        _collect(tmp_path, monkeypatch, [dict(_STOCK, qty=90, market_val=8460)],
                 run=f"settle-{n}", at=stamp, balance=[funds()])
    _rotate(tmp_path)
    data = evaluate(writer, period=WINDOW)
    row = lots(data)["carry"]
    assert row["contracts_open"] == 0 and row["lifetime"] == SHORT
    assert row["last_observed_at_ms"] == delivery-1 and row["observation_count"] == 1
    assert resources(data)["USD", None]["observation_count"] == 2


@pytest.mark.parametrize("field,value", [("trd_env", "SIMULATE"), ("futu_account_id", "9000")])
def test_balance_before_valuation_cannot_cover_a_foreign_or_simulated_fill(tmp_path, monkeypatch, field, value):
    writer = _db(tmp_path)
    assert _collect(tmp_path, monkeypatch, [option_row()], balance=[funds()], balance_at=TICK-1) == ["ok"]
    event = option("p", "open", 1, price="2")
    writer.upsert_trade_event(replace(event, raw_payload={**event.raw_payload, field: value}))
    _rotate(tmp_path)
    for at in (TICK-1, TICK):
        data = evaluate(writer, period=EvaluationWindow("observation", START-1, at))
        row = lots(data)["p"]
        assert row["lifetime"] == UNKNOWN and not row["insufficient_count"]
        assert "obligation_quantity_or_release_unverified" in row["reasons"]


def test_concurrent_obligations_cannot_identify_which_account_asset_is_short(tmp_path, monkeypatch):
    writer = put(tmp_path)
    writer.upsert_trade_event(option("p2", "open", 2, symbol="OTHER"))
    _collect(tmp_path, monkeypatch, [option_row()], balance=[funds(10000)])
    data = evaluate(writer)
    assert len(lots(data)) == 2
    assert all(row["lifetime"] == UNKNOWN and row["observation_count"] == 1 for row in lots(data).values())


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("stamp", ["observed_at_utc", "source_as_of_utc", "as_of_utc"])
def test_attested_position_time_must_match_the_covered_shares(tmp_path, monkeypatch, stamp, offset):
    from datetime import datetime, timezone

    writer = put(tmp_path)
    writer.upsert_trade_event(option("c", "open", 1, option_type="call"))
    row = dict(_STOCK, qty=50, market_val=4700, can_sell_qty=15)
    row[stamp] = datetime.fromtimestamp((TICK+offset)/1000, timezone.utc).isoformat()
    _collect(tmp_path, monkeypatch, [row, option_row()], balance=[funds()])
    before = evaluate(writer)
    _rotate(tmp_path)
    data = evaluate(writer)
    assert data == before and data["period"]["valuation_end_at_ms"] == TICK
    assert lots(data)["p"]["lifetime"] == SHORT
    assert val(_homes(data)["USD"], "known_subtotal") == 100
    point = resources(data)["USD", "SYNTH"]
    assert lots(data)["c"]["lifetime"] == (SHORT if not offset else UNKNOWN)
    assert lots(data)["c"]["observation_count"] == point["sellable_count"] == int(not offset)
    assert point["missing"].get("stock_time_conflict", 0) == int(bool(offset))


@pytest.mark.parametrize("case", ["profile", "omitted", "excluded", "duplicate", "default"])
def test_cc_watchlist_requires_an_explicit_matching_scope(tmp_path, monkeypatch, case):
    path, _ = runtime(tmp_path, monkeypatch)
    writer = put(tmp_path)
    data = json.loads(path.read_bytes())
    data["symbols"] = [{"symbol": "SYNTH", "broker": "US", "sell_call": {"enabled": True}}]
    row, = data["symbols"]
    if case == "omitted":
        row.pop("sell_call")
    if case == "excluded":
        row["accounts"] = ["other"]
    if case == "profile":
        row["use"] = ["call_base"]
        row.pop("sell_call")
        data["templates"]["call_base"]["sell_call"]["enabled"] = True
    if case == "duplicate":
        data["symbols"].append({**row, "sell_call": {"enabled": False}})
    if case == "default":
        row.update(symbol="OTHER")
    path.write_text(json.dumps(data))
    _collect(tmp_path, monkeypatch, [_STOCK, option_row()], balance=[funds()])
    _rotate(tmp_path)
    active = resources(evaluate(writer))["USD", "SYNTH"]
    assert active.get("cc_enabled") is (True if case == "profile" else None)
    assert active["cc_enabled_count"] == int(case == "profile")
