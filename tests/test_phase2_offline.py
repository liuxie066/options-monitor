"""Offline Phase 2. Only synthetic inputs, local fake proxy and in-memory sends."""

from dataclasses import replace
from datetime import timedelta
import json
import sqlite3
import pytest

from src.application.analysis.contracts import canonical_json_sha256 as digest, format_utc_iso
from src.application.analysis.offline_instant import FixtureRun, seal, instant_input
from src.application.analysis.offline_prompt import OfflinePrompts, FixtureGrant, identity
from test_pr0b_deharness_cutoff import _feishu_p2p_payload, _seed_wechat_private_binding, feishu_inbound, wechat_inbound
from test_pr1b1_offline import source, NOW
from test_pr1b0_sandbox_trial import _fixture_result


def projection(auth):
    stamp = format_utc_iso(NOW)
    binding = [auth.source_run_id, auth.real_account, auth.market, auth.config_generation_id, auth.config_sha256]
    refs = {
        role: dict(binding=binding)
        for role in ("required_data_snapshot", "status_index", "owner_snapshots", "prepared_portfolio_context")
    }
    refs["required_data_snapshot"]["quotes"] = {"AAPL": dict(spot=100, source_observed_at=stamp)}
    p = dict(
        schema="runtime_portfolio_snapshot.v2",
        binding=binding,
        positions_schema="broker_positions.v2",
        cash_schema="broker_cash.v3",
        replay_bindings={k: digest(v) for k, v in refs.items()},
        observed={k: stamp for k in ("positions", "cash", "ledger", "occupation", "required")},
        stocks={
            "AAPL": dict(currency="USD", shares=15, avg_cost=80, cost_basis_complete=True, market_value=1500),
            "MSFT": dict(shares=9988),
        },
        options_complete=True,
        options=[],
        currency="USD",
        cash=4200,
        secured=800,
        cash_balance_reliable=True,
    )
    c = dict(
        binding=binding,
        schema="opening_candidate_snapshot.v5",
        sealed_at_utc=stamp,
        universe_status="complete",
        items=[
            dict(
                symbol="AAPL",
                strategy_mode="put",
                normalized_input=dict(strike=80, dte=20, currency="USD", observed_at_utc=stamp),
            )
        ],
        required_data_manifest_sha256=p["replay_bindings"]["required_data_snapshot"],
    )
    return FixtureRun(1, p, c, refs, seal(p, c, refs), {k: 60 for k in (*p["observed"], "quote", "candidates")})


@pytest.fixture
def app(tmp_path, example_config_path, monkeypatch):
    from src.application.bot import host, channel_facade, local_harness
    from src.application.channels import plugins

    monkeypatch.setattr(plugins, "channel_plugin_installed", lambda _channel: True)
    for owner, name in [
        (host, "run_contract"),
        (channel_facade, "run_channel_request"),
        (local_harness, "run_local_request"),
        (local_harness, "run_prepared_contract"),
    ]:
        monkeypatch.setattr(owner, name, lambda *a, **kw: pytest.fail("legacy path"))
    from pathlib import Path
    from src.application.config_yaml import build_yaml_runtime_config_file

    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "synthetic.yaml"
    config.write_text(
        (root / "configs/examples/config.yaml.example")
        .read_text()
        .replace("  lx:", "  acct_alpha:")
        .replace("[lx]", "[acct_alpha]")
    )
    build_yaml_runtime_config_file(
        repo_root=root, market="us", config_path=config, output_config_path=example_config_path
    )
    auth = source(tmp_path)().authorization
    run = projection(auth)
    bot = tmp_path / "config.bot.json"
    bot.write_text('{"bot":{"enabled":true,"read_markets":["us"]}}')
    wx = tmp_path / "fakewx"
    _seed_wechat_private_binding(wx, user_id="wx_u1", context_token="fixture-only-context")
    grants = {}
    clock = [0.0]

    def request(text="/prompt Review privatecanary holdings", channel="feishu", mid="event1", **kw):
        cfg = dict(config_path=str(example_config_path), bot_config_path=str(bot), received_monotonic=clock[0])
        if channel == "feishu":
            return feishu_inbound.feishu_payload_to_inbound_request(
                _feishu_p2p_payload(text=text, message_id=mid, **kw),
                bot_reply_options={"reply_sender_identity": "fake-app"},
                **cfg,
            )
        return wechat_inbound.wechat_clawbot_message_to_bot_request(
            dict(
                from_user_id="wx_u1",
                context_token="fixture-only-context",
                message_id=mid,
                chat_type="private",
                item_list=[dict(type=1, text_item=dict(text=text))],
                **kw,
            ),
            state_dir=str(wx),
            **cfg,
        )

    for ch in ("feishu", "wechat"):
        req = request(channel=ch)
        grants[identity(req)] = [
            FixtureGrant(auth, req.reply_context["reply_sender_identity"], req.config_path, req.bot_config_path, 7200)
        ]
    a = OfflinePrompts(
        tmp_path, grants, lambda _: [run], clock=lambda: clock[0], utc=lambda: NOW + timedelta(seconds=clock[0])
    )
    a.request = request
    a.now = clock
    a.run = run
    a.auth = auth
    yield a
    a.close()


def answer(rid, ex):
    obj = _fixture_result("empty_findings")
    obj.update(
        kind="instant",
        run_id=rid,
        snapshot_sha256=ex.snapshot_sha256,
        scope=ex.snapshot["scope"],
        summary="No findings answercanary.",
    )
    return obj


@pytest.mark.parametrize("ch", ["feishu", "wechat"])
def test_private_exchange(app, ch):
    req = app.request(channel=ch)
    status = app.receive(req)
    assert status.code == "pending"
    cid = status.command
    assert app.receive(req) == status
    assert app.consume(cid, answer).code == "reply_committed"
    assert not app.handles
    for db in (app.im, app.runner.db, app.runner.budget.db):
        dump = " ".join(db.iterdump())
        assert not any(x in dump for x in ("privatecanary", "answercanary", "fixture-only-context"))
    assert app.send_fixture(cid)
    assert not app.send_fixture(cid) and len(app.sent) == 1
    app.latest = lambda a: pytest.fail("replay took snapshot")
    assert app.receive(req).code == "reply_committed"
    app.grants.clear()
    assert app.receive(req).code == "denied"


@pytest.mark.parametrize(
    "text",
    [
        " /prompt hello",
        "/PROMPT hello",
        "/promptx hi",
        "/prompt\u200b hi",
        "/prompt",
        "/prompt /confirm abc",
        "/prompt 确认执行",
        "/prompt acct_alpha",
        "/prompt " + "y" * 501,
    ],
)
def test_invalid(app, text):
    assert app.receive(app.request(text)).code in ("help", "denied", "silent")
    assert not app.handles and not app.runner.budget.pending()


def test_provenance(app):
    from src.application.agent_tool_contracts import AgentToolError

    with pytest.raises(AgentToolError, match="failed to extract Feishu text"):
        app.request(message_type="post")
    for params in (
        {"chat_type": "group"},
        {"chat_type": None},
        {"extra_message": {"parent_id": "other"}},
    ):
        req = app.request(**params)
        assert app.receive(req).code == "silent"
    for req in (
        replace(app.request(), native_text=None),
        replace(app.request(channel="wechat"), chat_kind="unknown"),
        replace(app.request(), native_message_id="other"),
    ):
        assert app.receive(req).code == "silent"
    assert app.receive(app.request("/status")).code == "pass_through"
    assert not app.handles and not app.im.execute("SELECT * FROM inbound_command_audit").fetchall()


def test_authority_and_replay(app):
    req = app.request()
    app.grants[identity(req)] *= 2
    assert app.receive(req).code == "denied"
    app.grants[identity(req)].pop()
    assert app.receive(req).code == "denied"
    req = app.request(mid="authorized")
    first = app.receive(req)
    assert app.receive(app.request("/prompt diff", mid="authorized")).code == "denied"
    assert app.receive(app.request(mid="again")).code == "rejected_busy"
    assert len(app.handles) == 1
    app.grants[identity(req)][0] = replace(
        app.grants[identity(req)][0], scope=replace(app.auth, account_alias="account_b")
    )
    assert app.receive(app.request("取消分析", mid="stop")).code == "denied"
    assert app.receive(req).code == "denied"
    assert app.consume(first.command, answer).code == "auth_revoked"
    assert not app.outgoing


def test_cancel_replace(app):
    first = app.receive(app.request())
    cancel = app.request("取消当前分析，改为 /prompt Another question", mid="stop")
    new = app.receive(cancel)
    assert new.code == "pending"
    assert app.receive(cancel) == new
    assert app.consume(first.command, answer).code == "cancelled"
    assert list(app.handles) == [new.command]
    assert app.receive(app.request("停止分析", mid="stop2")).code == "cancelled"
    assert not app.handles
    assert "Another question" not in " ".join(app.im.iterdump())


@pytest.mark.parametrize(
    "fault",
    [
        "old",
        "mixed",
        "market",
        "generation",
        "version",
        "missing",
        "manifest",
        "quote",
        "cash",
        "policy",
        "ambiguous",
        "run_ref",
        "future",
    ],
)
def test_latest(app, fault):
    run = app.run
    p, c, r = run.portfolio, run.candidates, run.references
    old = format_utc_iso(NOW - timedelta(days=1))
    if fault == "old":
        p["observed"] = {k: old for k in p["observed"]}
    if fault in ("mixed", "market", "generation"):
        c["binding"] = list(c["binding"])
        c["binding"][{"mixed": 0, "market": 2, "generation": 3}[fault]] = "outside"
    if fault == "version":
        p["schema"] = "runtime_portfolio_snapshot.v1"
    if fault == "missing":
        r.pop("owner_snapshots")
    if fault == "manifest":
        c["required_data_manifest_sha256"] = "0" * 64
    if fault == "quote":
        r["required_data_snapshot"]["quotes"]["AAPL"]["source_observed_at"] = old
        p["replay_bindings"]["required_data_snapshot"] = c["required_data_manifest_sha256"] = digest(
            r["required_data_snapshot"]
        )
    if fault == "cash":
        p["cash_balance_reliable"] = False
    if fault == "policy":
        run.max_age.pop("ledger")
    if fault == "run_ref":
        r["required_data_snapshot"]["binding"] = []
    if fault == "future":
        p["observed"]["cash"] = format_utc_iso(NOW + timedelta(seconds=1))
    latest = replace(run, sequence=2, seal=seal(p, c, r))
    runs = [projection(app.auth), latest]
    if fault == "ambiguous":
        runs.append(latest)
    if fault in ("quote", "cash"):
        ex = instant_input(app.auth, runs, "Review", NOW)
        assert "MSFT" not in str(ex.snapshot) and "acct_alpha" not in str(ex.snapshot)
        assert "iv_missing" in ex.snapshot["gaps"]
        if fault == "quote":
            assert ex.snapshot["positions"]["stocks"][0]["market_value"] is None
            assert not any(f["field"] == "spot" for f in ex.facts)
        else:
            assert ex.snapshot["funds"]["balances"][0]["available_cash"] is None
    else:
        from src.application.analysis.offline_budget import Refused

        with pytest.raises(Refused):
            instant_input(app.auth, runs, "Review", NOW)


@pytest.mark.parametrize(
    "point",
    [
        "before_backfill",
        "after_backfill",
        "during",
        "timeout",
        "changed",
        "busy",
        "bad_number",
        "bad_scope",
        "before_commit",
    ],
)
def test_fences(app, point, monkeypatch):
    cid = app.receive(app.request()).command
    runner = app.runner

    def stop():
        assert app.receive(app.request("取消分析", mid="cancel")).code == "cancelled"

    if point == "before_backfill":
        original = runner.occupy

        def occupy(*args):
            key = original(*args)
            stop()
            return key

        monkeypatch.setattr(runner, "occupy", occupy)
    if point == "after_backfill":
        original = runner.launch

        def launch(key):
            stop()
            original(key)

        monkeypatch.setattr(runner, "launch", launch)
    if point == "before_commit":
        original = runner.render

        def render(*args):
            body = original(*args)
            app.grants.clear()
            return body

        monkeypatch.setattr(runner, "render", render)

    def result(rid, ex):
        obj = answer(rid, ex)
        if point == "during":
            stop()
        if point == "timeout":
            app.now[0] = 175
            app.tick()
        if point == "changed":
            app.grants.clear()
        if point == "busy":
            other = app.receive(app.request(channel="wechat"))
            assert app.consume(other.command, answer).code == "rejected_busy"
        if point == "bad_number":
            obj["evidence_refs"] = [dict(fact_id="f1", unit="USD", value=900)]
        if point == "bad_scope":
            obj["scope"] = {**obj["scope"], "market": "HK"}
        return obj

    code = app.consume(cid, result).code
    if point in ("before_backfill", "after_backfill", "during"):
        assert code == "cancelled"
        assert not runner.budget.pending()
        if point != "during":
            assert not runner.db.execute("SELECT 1 FROM analysis_event WHERE code='running'").fetchone()
    elif point in ("changed", "before_commit"):
        assert code == "auth_revoked" and not app.outgoing
    elif point == "timeout":
        assert code == "timed_out"
    elif point == "busy":
        assert code == "reply_committed"
    else:
        assert code == "failed"
    assert not app.handles and not app.sent


@pytest.mark.parametrize("point", ["claim", "send", "unknown", "ttl", "binding", "lease"])
def test_send_guard(app, point):
    cid = app.receive(app.request(channel="wechat")).command
    assert app.consume(cid, answer).code == "reply_committed"
    key = "wechat:" + cid
    if point == "claim":
        app.grants.clear()
    if point == "ttl":
        app.now[0] = 3600
        app.tick()

    def change():
        if point == "send":
            app.grants.clear()
        if point == "binding":
            _seed_wechat_private_binding(
                app.runner.root.parent / "fakewx", user_id="wx_u1", context_token="new-context"
            )
        if point == "lease":
            with app.im:
                app.im.execute("UPDATE bot_reply_outbox SET attempt_count=attempt_count+1")

    assert not app.send_fixture(cid, before_send=change, outcome="unknown" if point == "unknown" else "delivered")
    assert not app.send_fixture(cid)
    assert len(app.sent) == int(point == "unknown")
    status = app.im.execute("SELECT status FROM bot_reply_outbox WHERE delivery_key=?", (key,)).fetchone()[0]
    if point == "unknown":
        assert status == "delivery_unknown"


def test_lock_deadline(app):
    cid = app.receive(app.request()).command
    with app.store._connect() as other:
        other.execute("BEGIN IMMEDIATE")
        app.now[0] = 175
        app.tick()
        assert app.row(cid)["state"] == "pending" and not app.handles
        app.now[0] = 180
        app.tick()
    app.tick()
    assert app.row(cid)["state"] == "timed_out"
    assert not app.outgoing


@pytest.mark.parametrize("phase", ["pending", "starting", "committed", "outgoing"])
def test_restart(app, phase, monkeypatch):
    req = app.request()
    cid = app.receive(req).command
    if phase == "starting":
        app.runner.occupy(cid, "1" * 32, app._export(cid), 180)
    if phase == "committed":
        original = app.runner._move

        def crash(key, states, target, **kw):
            if target == "completed":
                raise SystemExit
            return original(key, states, target, **kw)

        monkeypatch.setattr(app.runner, "_move", crash)
        with pytest.raises(SystemExit):
            app.consume(cid, answer)
    if phase == "outgoing":
        assert app.consume(cid, answer).code == "reply_committed"
    app.close()
    app.__init__(
        app.runner.root.parent, app.grants, lambda _: pytest.fail("replayed"), clock=lambda: 0, utc=lambda: NOW
    )
    assert app.receive(req).code == ("reply_committed" if phase in ("committed", "outgoing") else "lost")
    assert not app.send_fixture(cid)
    assert not app.runner.db.execute("SELECT * FROM analysis_run WHERE state='interrupted'").fetchall()


def test_early_control_replay_cannot_cancel_next_job(app):
    first = app.receive(app.request())
    ctrl = app.request("取消当前分析，改为 /prompt Next", mid="control")
    assert app.receive(ctrl, early=True).code == "cancelled"
    assert app.row(first.command)["state"] == "cancelled"
    assert not app.handles
    second = app.receive(app.request(mid="second"))
    assert app.receive(ctrl, early=True).code == "cancelled"
    assert app.receive(ctrl).code == "rejected_busy"
    assert app.row(second.command)["state"] == "pending"
    assert app.receive(app.request("停止分析", mid="control")).code == "denied"


def test_conflicting_outbox_rolls_back_and_closes(app):
    cid = app.receive(app.request()).command
    app.store.enqueue_reply(delivery_key="feishu:" + cid, channel="feishu", payload={"text": "other"})
    assert app.consume(cid, answer).code == "unavailable"
    assert not app.outgoing and not app.handles
    app.tick()
    assert app.row(cid)["state"] == "failed"
    assert app.receive(app.request(mid="next")).code == "pending"


def test_cancel_during_reservation(app, monkeypatch):
    cid = app.receive(app.request()).command
    original = app.runner.budget.reserve

    def reserve(*args):
        app.receive(app.request("取消分析", mid="cancel"))
        return original(*args)

    monkeypatch.setattr(app.runner.budget, "reserve", reserve)
    assert app.consume(cid, answer).code == "cancelled"
    assert not app.runner.budget.pending()


def test_main_path_does_not_launch_replacement_before_cleanup(app):
    cid = app.receive(app.request()).command

    seen = []

    def fixture(rid, ex):
        seen.append(app.receive(app.request("取消当前分析，改为 /prompt new", mid="ctrl")).code)
        return answer(rid, ex)

    assert app.consume(cid, fixture).code == "cancelled"
    assert seen == ["rejected_busy"]
    assert not app.handles and not app.sent


@pytest.mark.parametrize("lock", ["im", "runner"])
def test_watchdog_independent_of_writer(app, lock):
    import sqlite3
    from contextlib import closing

    cid = app.receive(app.request()).command
    runner = app.runner

    seen = []

    def locked(rid, ex):
        path = app.store.path if lock == "im" else runner.root / "analysis_runner.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("BEGIN IMMEDIATE")
            app.now[0] = 175
            app.tick()
            seen.append((bool(app.handles), list(runner.signals)))
            app.now[0] = 180
            app.tick()
            seen.append((bool(app.handles), list(runner.signals)))
        app.tick()
        return answer(rid, ex)

    assert app.consume(cid, locked).code == "timed_out"
    key = app.row(cid)["run_id"], 1
    assert seen == [(False, [(key, "TERM")]), (False, [(key, "TERM"), (key, "KILL")])]
    assert not runner.budget.pending() and not runner.live
    assert not app.sent and not runner.deferred


def test_verified_contract_fact(app):
    cid = app.receive(app.request()).command

    def result(rid, ex):
        from src.application.analysis.offline_validation import _quantity

        obj = answer(rid, ex)
        fact = next(f for f in ex.facts if f["field"] == "strike")
        assert fact["side"] == "put" and fact["boundary_path"] == "c1"
        obj["findings"] = [
            dict(
                topic="AAPL",
                interpretation=_quantity(fact),
                evidence_refs=[{k: fact[k] for k in ("fact_id", "unit", "value")}],
            )
        ]
        return obj

    assert app.consume(cid, result).code == "reply_committed"
    assert "AAPL put c1 strike 80 USD" in app.outgoing[cid][1]


def test_cancel_reply_revoked_before_send(app):
    cid = app.receive(app.request()).command
    assert app.receive(app.request("取消分析", mid="cancel")).code == "cancelled"
    assert app.outgoing[cid][1] == "cancelled"
    app.grants.clear()
    assert not app.send_fixture(cid)
    assert app.row(cid)["state"] == "cancelled" and not app.sent


def test_auth_revocation_during_timeout(app):
    cid = app.receive(app.request()).command
    app.grants.clear()
    app.now[0] = 175
    app.tick()
    assert app.row(cid)["state"] == "timed_out" and not app.outgoing


def test_restart_uncertain_delivery(app):
    cid = app.receive(app.request()).command
    assert app.consume(cid, answer).code == "reply_committed"
    with pytest.raises(SystemExit):
        app.send_fixture(cid, before_send=lambda: (_ for _ in ()).throw(SystemExit))
    app.close()
    app.__init__(
        app.runner.root.parent, app.grants, lambda _: pytest.fail("replayed"), clock=lambda: 0, utc=lambda: NOW
    )
    assert app.im.execute("SELECT status FROM bot_reply_outbox").fetchone()[0] == "delivery_unknown"
    assert not app.send_fixture(cid)


def test_cancel_after_commit_does_not_retract(app):
    cid = app.receive(app.request()).command
    assert app.consume(cid, answer).code == "reply_committed"
    assert app.receive(app.request("停止分析", mid="later")).code == "no_active_run"
    assert app.send_fixture(cid)
    assert len(app.sent) == 1


def test_untrusted_wechat_no_private_flag(app):
    req = app.request(channel="wechat")
    packet = dict(
        from_user_id="wx_u1",
        context_token="fixture-only-context",
        message_id="m",
        item_list=[dict(type=1, text_item=dict(text="/prompt hello"))],
    )
    unknown = wechat_inbound.wechat_clawbot_message_to_bot_request(
        packet,
        config_path=req.config_path,
        bot_config_path=req.bot_config_path,
        state_dir=req.reply_context["state_dir"],
        received_monotonic=0,
    )
    assert app.receive(unknown).code == "silent" and not app.handles


def test_option_and_strategy_scope(app):
    run = app.run
    p = run.portfolio
    p["options"] = [
        dict(symbol="AAPL", side="call", currency="USD", strike=129, contracts=2, expiration="2027-01-01"),
        dict(symbol="MSFT"),
    ]
    p["strategies"] = {"AAPL": {"sell_put": {"min_strike": 70, "max_strike": 80}}}
    run = replace(run, seal=seal(p, run.candidates, run.references))
    ex = instant_input(app.auth, [run], "Review", NOW)
    assert [o["symbol"] for o in ex.snapshot["positions"]["options"]] == ["AAPL"]
    assert any(f["side"] == "call" and f["boundary_path"] == "o1" and f["value"] == 129 for f in ex.facts)
    assert any(f["side"] == "sell_put" and f["boundary_path"] == "min_strike" and f["value"] == 70 for f in ex.facts)


def test_stale_epoch_no_activation(app):
    from src.application.analysis.offline_budget import Refused

    cid = app.receive(app.request()).command
    key = app.runner.occupy(cid, "f" * 32, app._export(cid), 180)
    with pytest.raises(Refused):
        app.runner.launch((key[0], 2))
    assert app.runner.budget.get(key) is None and not app.runner.live
    app.runner.cancel(key)


def test_finding_17_post_commit_runner_db_lock_defers_completed_not_failed(app):
    cid = app.receive(app.request()).command
    orig_commit = app._commit
    lock_conn = sqlite3.connect(app.runner.root / "analysis_runner.sqlite3", isolation_level=None)
    lock_conn.execute("PRAGMA busy_timeout=0")
    try:
        def _commit_then_lock(*args, **kwargs):
            state = orig_commit(*args, **kwargs)
            lock_conn.execute("BEGIN IMMEDIATE")
            return state

        app._commit = _commit_then_lock
        res = app.consume(cid, answer)
        assert res.code == "reply_committed"
        row = app.row(cid)
        key = (row["run_id"], row["epoch"])
        assert key in app.runner.deferred
        assert app.runner.deferred[key][1] == "completed"
        assert app.send_fixture(cid)
    finally:
        if lock_conn.in_transaction:
            lock_conn.execute("ROLLBACK")
        lock_conn.close()

    app.tick()
    assert app.runner.row(row["run_id"])["state"] == "completed"


def test_finding_18_freshness_evaluates_against_live_clock_accepts_fresher_and_rejects_stale(app):
    # 1. Fresher snapshot arriving after enqueue (t=10s) is accepted, NOT refused as 'future source'
    cid1 = app.receive(app.request(mid="fresh_1")).command
    app.now[0] = 10.0
    newer_ts = format_utc_iso(NOW + timedelta(seconds=10))
    p = json.loads(json.dumps(app.run.portfolio))
    for k in p["observed"]:
        p["observed"][k] = newer_ts
    c = json.loads(json.dumps(app.run.candidates))
    c["sealed_at_utc"] = newer_ts
    fresher_run = FixtureRun(
        2, p, c, app.run.references, seal(p, c, app.run.references), dict(app.run.max_age)
    )
    app.latest = lambda _scope: [fresher_run]
    assert app.consume(cid1, answer).code == "reply_committed"
    assert app.send_fixture(cid1)

    # 2. Snapshot 50s old at enqueue (max_age=60s) becomes stale after waiting until t=100s
    app.now[0] = 0.0
    old_ts = format_utc_iso(NOW - timedelta(seconds=50))
    p_old = json.loads(json.dumps(app.run.portfolio))
    for k in p_old["observed"]:
        p_old["observed"][k] = old_ts
    c_old = json.loads(json.dumps(app.run.candidates))
    c_old["sealed_at_utc"] = old_ts
    old_run = FixtureRun(
        3, p_old, c_old, app.run.references, seal(p_old, c_old, app.run.references), dict(app.run.max_age)
    )
    app.latest = lambda _scope: [old_run]
    cid2 = app.receive(app.request(mid="stale_2")).command
    app.now[0] = 100.0
    assert app.consume(cid2, answer).code == "failed"


def test_finding_19_control_retry_calls_stop_expiry_boundary_and_virtual_clock_outbox_purge(app):
    # 1. Control retry still invokes _stop(target) idempotently if first _stop failed after DB write
    cid1 = app.receive(app.request(mid="f19_run1")).command
    orig_stop = app._stop
    calls = {"n": 0}

    def _flaky_stop(target_cid):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("transient runner lock")
        return orig_stop(target_cid)

    app._stop = _flaky_stop
    cancel_req = app.request("取消分析", mid="f19_cancel1")
    first_try = app.receive(cancel_req)
    assert first_try.code == "unavailable"
    assert calls["n"] == 1
    assert cid1 in app.handles
    assert app.receive(cancel_req).code == "cancelled"
    assert calls["n"] == 2
    assert cid1 not in app.handles

    # 2. Grant expiring in (0, 1)s window cleanly returns auth_revoked (not unavailable/unresolved)
    app._stop = orig_stop
    req2 = app.request(mid="f19_exp")
    app.grants[identity(req2)][0] = replace(app.grants[identity(req2)][0], expires=app.clock() + 0.5)
    cid2 = app.receive(req2).command
    assert app.consume(cid2, answer).code == "auth_revoked"
    assert cid2 not in app.unresolved

    # 3. Advancing virtual clock +3601s and calling tick() scrubs DB outbox payload_json
    req3 = app.request(mid="f19_ttl")
    app.grants[identity(req3)][0] = replace(app.grants[identity(req3)][0], expires=app.clock() + 7200)
    cid3 = app.receive(req3).command
    assert app.consume(cid3, answer).code == "reply_committed"
    app.now[0] += 3601.0
    app.tick()
    outbox_row = app.im.execute(
        "SELECT payload_json, status FROM bot_reply_outbox WHERE delivery_key=?",
        (f"feishu:{cid3}",),
    ).fetchone()
    assert outbox_row["payload_json"] == "{}"


def test_finding_20_short_domain_questions_allowed_and_escaped_punctuation_echo_blocked(app):
    # 1. Legitimate short symbol/domain questions succeed without false echo refusal
    for idx, q in enumerate(("AAPL", "put", "strike", "USD", "iv", "2026")):
        cid = app.receive(app.request(f"/prompt {q}", mid=f"f20_ok_{idx}")).command
        assert app.consume(cid, answer).code == "reply_committed", q
        assert app.send_fixture(cid)

    # 2. Model echoing a punctuated question (sell-put?) is caught BEFORE markdown escaping turns '-' into '\-'
    cid_bad = app.receive(app.request("/prompt explain sell-put?", mid="f20_echo")).command

    def _echo_answer(rid, ex):
        obj = answer(rid, ex)
        obj["summary"] = "No findings for explain sell-put? today."
        return obj

    assert app.consume(cid_bad, _echo_answer).code == "failed"

