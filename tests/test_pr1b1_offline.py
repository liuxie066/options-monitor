"""Isolated synthetic Phase 1 weekly tests. No real launch or provider."""

from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from src.application.analysis.offline_runner import OfflineRunner, Refused
from src.application.analysis.offline_budget import Budget
from src.application.analysis.trial_1b0 import evaluate_1b0_gate
from src.application.analysis.weekly_export import export_weekly_analysis_snapshot
from test_pr1a_weekly_analysis_export import _build_fixture_run
from test_pr1b0_sandbox_trial import _fixture_result

NOW = datetime(2026, 12, 18, 15, 59, tzinfo=timezone.utc)
SHA = "a" * 64


def source(path):
    fx = _build_fixture_run(path)

    def export():
        return export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )

    return export


def result(runner, key):
    row = runner.row(key[0])
    data = _fixture_result("empty_findings")
    data.update(run_id=key[0], snapshot_sha256=row["snapshot_sha256"], scope=runner.source(row).snapshot["scope"])
    return data


@pytest.fixture
def runner(tmp_path):
    now = [0.0]
    obj = OfflineRunner(tmp_path, source(tmp_path), clock=lambda: now[0], utc=lambda: NOW + timedelta(seconds=now[0]))
    obj.now = now
    yield obj
    obj.close()


def test_real_gate_closed_and_one_exchange(runner):
    assert not evaluate_1b0_gate(
        execution_os="Darwin", used_real_pinned_linux_cli=False, artifact=None, evidence_items=[]
    ).ready_for_1b1
    rid = runner.submit("synthetic-question")
    assert runner.submit("synthetic-question") == rid
    key = runner.start(rid)
    with pytest.raises(Refused):
        runner.start(runner.submit("next"))
    raw = runner.exchange(key, result(runner, key))
    assert runner.row(rid)["state"] == "validating"
    assert runner.budget.get(key)["requests"] == 1
    assert runner.budget.get(key)["amount"] > len(raw)
    assert not runner.live and not runner.proxies
    with pytest.raises(Refused):
        runner.exchange(key, {})
    assert "synthetic-question" not in " ".join(runner.db.iterdump())


@pytest.mark.parametrize("when", [0, 175, 180])
def test_revoke_and_unknown_cost(runner, when):
    key = runner.start(runner.submit("a"))
    runner.budget.send_once(key)
    with pytest.raises(Refused):
        runner.budget.send_once(key)
    with pytest.raises(Refused):
        runner.cancel((key[0], 2))
    runner.now[0] = when
    runner.cancel(key)
    runner.cancel(key)
    assert runner.budget.get(key)["state"] == "unknown"
    runner.now[0] = min(when + 5, 180)
    runner.tick(key)
    assert runner.signals == [(key, "TERM"), (key, "KILL")]
    assert runner.row(key[0])["state"] == "interrupted"
    assert runner.row(key[0])["reason_code"] == ("cancelled" if when == 0 else "timed_out")
    other = runner.submit("b")
    with pytest.raises(Refused):
        runner.start(other)
    with pytest.raises(Refused):
        runner.reconcile(key, 0, SHA, "not-authorized")
    proof = runner.budget.settle(key, 2, SHA, manual=True)
    runner.reconcile(key, 2, SHA, "offline-reviewer")
    runner.reconcile(key, 2, SHA, "offline-reviewer")
    assert runner.budget.get(key)["proof"] == proof
    with pytest.raises(Refused):
        runner.reconcile(key, 0, SHA, "offline-reviewer")
    runner.start(other)


def test_late_settlement_does_not_accept_output(runner):
    key = runner.start(runner.submit("a"))
    runner.budget.send_once(key)
    runner.now[0] = 175
    runner.tick(key)
    runner.now[0] = 179.9
    runner.budget.settle(key, 7, SHA)
    assert runner.budget.get(key)["state"] == "settled_late"
    runner.now[0] = 180
    runner.tick(key)
    with pytest.raises(Refused):
        runner.finish(key, SHA, wrapper_exit=0, runtime_exit=0)
    assert runner.row(key[0])["state"] == "timed_out"


def test_daily_and_reservation_idempotence(tmp_path):
    b = Budget(tmp_path, 10, 12)
    key = ("a" * 32, 1)
    try:
        b.reserve(key, SHA, NOW, 10)
        b.reserve(key, SHA, NOW, 10)
        with pytest.raises(Refused):
            b.reserve(key, SHA, NOW, 9)
        b.send_once(key)
        for delay in (0, 1, 2):
            with pytest.raises(Refused):
                b.reserve(("b" * 32, 1), SHA, NOW + timedelta(days=delay), 3)
        b.settle(key, 8, SHA)
        assert b.reserve(key, SHA, NOW, 10)["state"] == "settled"
        with pytest.raises(Refused):
            b.reserve(("b" * 32, 1), SHA, NOW + timedelta(hours=1), 5)
        b.reserve(("b" * 32, 1), SHA, NOW + timedelta(hours=1), 4)
        b.revoke(("b" * 32, 1))
        with pytest.raises(Refused):
            b.send_once(("b" * 32, 1))
    finally:
        b.db.close()


@pytest.mark.parametrize("fault", ["readonly", "oversize", "disk", "oom"])
def test_start_failures(runner, fault, monkeypatch):
    rid = runner.submit("a")
    if fault == "readonly":
        runner.budget.db.execute("PRAGMA query_only=1")
    elif fault == "oversize":
        runner.budget.per_run = 1
    else:

        def fail(*args):
            raise MemoryError if fault == "oom" else OSError(28, "full")

        monkeypatch.setattr(runner.budget, "reserve", fail)
    with pytest.raises((Refused, sqlite3.Error, MemoryError, OSError)):
        runner.start(rid)
    assert runner.row(rid)["state"] in {"failed", "interrupted"}
    assert not runner.live


@pytest.mark.parametrize("point", ["before", "held", "in_flight"])
def test_restart_never_replays(tmp_path, point, monkeypatch):
    export = source(tmp_path)
    first = OfflineRunner(tmp_path, export)
    rid = first.submit("a")
    key = (rid, 1)
    if point == "before":

        def crash(*args):
            raise SystemExit

        monkeypatch.setattr(first.budget, "reserve", crash)
        with pytest.raises(SystemExit):
            first.start(rid)
    else:
        first.start(rid)
        if point == "in_flight":
            first.budget.send_once(key)
    first.close()
    other = OfflineRunner(tmp_path, export)
    try:
        assert other.row(rid)["state"] == "interrupted"
        assert other.submit("a") == rid
        assert not other.live
        other.reconcile(key, 0, SHA, "offline-reviewer")
        with pytest.raises(Refused):
            other.start(rid)
    finally:
        other.close()


def test_conflict_revoked_and_expired_source(runner, tmp_path):
    from dataclasses import replace
    from src.application.analysis.contracts import canonical_json_sha256

    rid = runner.submit("same")
    old = runner.export_current()
    versions = dict(old.trusted_versions, report_sha256="d" * 64)
    runner.export_current = lambda: replace(
        old, trusted_versions=versions, trusted_versions_sha256=canonical_json_sha256(versions)
    )
    with pytest.raises(Refused, match="request conflict"):
        runner.submit("same")
    with pytest.raises(Refused, match="source changed"):
        runner.start(rid)
    assert runner.row(rid)["state"] == "failed"
    assert runner.budget.get((rid, 1)) is None


def test_unclaimed_hold_blocks_dispatch(runner):
    key = ("a" * 32, 1)
    runner.budget.reserve(key, SHA, NOW, 1)
    with pytest.raises(Refused):
        runner.start(runner.submit("a"))
    assert not runner.live


def test_exchange_revoked_before_send(runner):
    key = runner.start(runner.submit("a"))

    def refuse():
        raise Refused("revoked")

    runner.export_current = refuse
    with pytest.raises(Refused):
        runner.exchange(key, {})
    assert runner.row(key[0])["state"] == "failed"
    assert runner.budget.get(key)["state"] == "released"


def test_budget_loss_blocks_slot(runner):
    key = runner.start(runner.submit("a"))
    runner.budget.send_once(key)
    runner.budget.db.close()
    runner.cancel(key)
    runner.now[0] = 5
    runner.tick(key)
    assert runner.row(key[0])["state"] == "interrupted"


def test_queued_cancel_and_expired_exchange(runner):
    rid = runner.submit("queued")
    runner.cancel((rid, 1))
    with pytest.raises(Refused):
        runner.start(rid)
    key = runner.start(runner.submit("clock"))
    runner.now[0] = 180
    with pytest.raises(Refused):
        runner.exchange(key, {})
    assert runner.row(key[0])["state"] == "timed_out"
    assert runner.budget.get(key)["state"] == "released"


def test_wrong_settlement_and_missing_budget(runner, tmp_path):
    key = runner.start(runner.submit("a"))
    runner.budget.send_once(key)
    runner.budget.settle(key, 3, SHA)
    with pytest.raises(Refused):
        runner.finish(key, "b" * 64, wrapper_exit=0, runtime_exit=0)
    assert runner.row(key[0])["state"] == "failed"
    runner.close()
    path = runner.root / "om-analysis-budget" / "budget.sqlite3"
    path.rename(path.with_suffix(".unavailable"))
    with pytest.raises(Refused, match="database pair"):
        OfflineRunner(tmp_path, runner.export_current)
    assert not path.exists()


def test_second_owner_cannot_recover_live_job(runner, tmp_path):
    key = runner.start(runner.submit("owned"))
    with pytest.raises(BlockingIOError):
        OfflineRunner(tmp_path, runner.export_current)
    assert runner.row(key[0])["state"] == "running"
    assert runner.budget.get(key)["state"] == "held"


@pytest.mark.parametrize("replacement", ["empty", "different", "missing_row"])
def test_confirmed_inflight_cannot_be_reconciled_from_lost_budget(tmp_path, replacement):
    export = source(tmp_path)
    first = OfflineRunner(tmp_path, export)
    key = first.start(first.submit("pending"))
    first.budget.send_once(key)
    account = first.root / "om-analysis-budget" / "budget.sqlite3"
    if replacement == "missing_row":
        first.budget.db.execute("DELETE FROM reservation")
    first.close()
    if replacement != "missing_row":
        account.rename(account.with_suffix(".original"))
        if replacement == "empty":
            account.touch()
        else:
            Budget(account.parent, 100, 100).db.close()
    with pytest.raises(Refused, match="budget"):
        OfflineRunner(tmp_path, export)
    if replacement == "empty":
        assert account.stat().st_size == 0
