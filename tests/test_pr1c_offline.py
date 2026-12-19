"""Offline drafts, authority checks and crash boundaries. No delivery."""

import json
import os

import pytest

from src.application.analysis import offline_drafts as drafts
from src.application.analysis.contracts import canonical_json_bytes, sha256_bytes
from src.application.analysis.offline_budget import Refused
from src.application.analysis.offline_drafts import OfflineDrafts, MANIFEST
from src.application.analysis.offline_validation import validate_and_render
from test_pr1a_weekly_analysis_export import END_CUTOFF, unavailable_evidence, _build_fixture_run
from test_pr1b0_sandbox_trial import _fixture_result, RUN_ID
from test_pr1b1_offline import SHA, source
from src.application.analysis.weekly_export import export_weekly_analysis_snapshot


@pytest.fixture
def app(tmp_path):
    instance = OfflineDrafts(tmp_path, source(tmp_path))
    yield instance
    instance.close()


def answer(rid, export, empty=False):
    obj = _fixture_result("empty_findings")
    obj.update(run_id=rid, scope=export.snapshot["scope"], snapshot_sha256=export.snapshot_sha256)
    if not empty:
        fact = next(f for f in export.facts if f["field"] == "rejection_stats.observed_count")
        ref = {k: fact[k] for k in ("fact_id", "value", "unit")}
        obj["summary"] = "Review observed evidence."
        obj["findings"] = [
            dict(topic="Observed subset", interpretation=f"Observed {fact['value']} rejections.", evidence_refs=[ref])
        ]
    return obj


def prepare(app):
    rid = app.submit("a")
    key = app.start(rid)
    raw = app.exchange(key, answer(rid, app.export_current()))
    output, stage, target = app.paths(key)
    output.mkdir(parents=True)
    (output / "result.json").write_bytes(raw)
    return key, output, stage, target


def test_complete_draft_integrity_and_zero_formal_writes(app, tmp_path):
    def formal():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (tmp_path / "runtime").rglob("*") if p.is_file()}

    before = formal()
    files = app.run_fixture("weekly", answer)
    assert len(before) > 0 and formal() == before
    (key,) = app.listed()
    assert app.run_fixture("weekly", lambda *_: pytest.fail("replayed")) == files
    assert app.commit_draft(key) == files
    receipt = json.loads(files["receipt.json"])
    assert receipt["run_id"] == key[0] and receipt["epoch"] == 1
    assert receipt["result_sha256"] == sha256_bytes(files["result.json"])
    assert receipt["result_bytes"] == len(files["result.json"])
    assert receipt["wrapper_exit_code"] == receipt["runtime_exit_code"] == 0
    assert receipt["cancelled"] is receipt["timed_out"] is False
    assert json.loads(files["validation.json"])["offline_fixture"] is True
    assert "确定性事实" in files["draft.md"].decode() and "Agent 解释" in files["draft.md"].decode()
    assert not list(app.root.rglob("run.json"))
    target = app.paths(key)[2]
    original = (target / "draft.md").read_bytes()
    (target / "draft.md").write_bytes(b"tampered")
    assert not list(app.listed())
    (target / "draft.md").write_bytes(original)
    (target / "extra").touch()
    with pytest.raises(Refused):
        app.read(key)
    assert not list(app.listed())


@pytest.mark.parametrize(
    "bad",
    ["scope", "digest", "id", "currency", "value", "borrow", "days", "ambiguous", "no_reason", "unsafe", "repeat"],
)
def test_fact_and_identity_rejection(app, bad):
    e = app.export_current()
    r = answer(RUN_ID, e)
    item = r["findings"][0]
    ref = item["evidence_refs"][0]
    if bad == "scope":
        r["scope"] = dict(r["scope"], market="HK")
    if bad == "digest":
        r["snapshot_sha256"] = SHA
    if bad == "id":
        r["run_id"] = "d" * 32
    if bad == "currency":
        ref["unit"] = "HKD"
    if bad == "value":
        ref["value"] += 1
    if bad == "borrow":
        r["summary"] = "Observed 2 rejections."
    if bad == "days":
        item["interpretation"] = "连续 2 天"
    if bad == "ambiguous":
        item["interpretation"] = "Several rejections."
    if bad == "no_reason":
        r["findings"] = []
    if bad == "unsafe":
        item["topic"] = "acct_alpha"
    if bad == "repeat":
        item["evidence_refs"].append(ref)
    with pytest.raises(ValueError):
        validate_and_render(e, RUN_ID, canonical_json_bytes(r))


@pytest.mark.parametrize("raw", [b'{"a":0,"a":1}', b"{}{}", b"NaN", b"x" * 65537, b"\xff", b"```json\n{}\n```"])
def test_strict_bytes(app, raw):
    with pytest.raises(ValueError):
        validate_and_render(app.export_current(), RUN_ID, raw)


@pytest.mark.parametrize("coverage", ["partial", "unavailable"])
def test_coverage_and_empty_draft(tmp_path, coverage):
    options = {"errors": [{"reason": "candidate_evidence_unavailable:OSError:/etc/passwd"}]}
    if coverage == "unavailable":
        options = dict(snapshots=[], errors=unavailable_evidence(END_CUTOFF, "no_candidate_snapshots")["errors"])
    fx = _build_fixture_run(tmp_path, **options)
    e = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    app = OfflineDrafts(tmp_path, lambda: e)
    try:
        files = app.run_fixture("a", lambda rid, x: answer(rid, x, empty=coverage == "unavailable"))
        assert coverage in files["draft.md"].decode()
        assert all(g in files["draft.md"].decode() for g in e.snapshot["gaps"])
        obj = answer(RUN_ID, e)
        obj["summary"] = "Total 2 rejections."
        with pytest.raises(Refused):
            validate_and_render(e, RUN_ID, canonical_json_bytes(obj))
    finally:
        app.close()


@pytest.mark.parametrize(
    "bad", ["symlink", "extra", "swap", "hardlink", "cancel", "occupied", "auth", "nonzero", "missing_exit"]
)
def test_no_visible_draft(app, bad):
    key, output, stage, target = prepare(app)
    path = output / "result.json"
    if bad == "symlink":
        actual = output.parent / "other"
        path.rename(actual)
        path.symlink_to(actual)
    if bad == "hardlink":
        os.link(path, output.parent / "link")
    if bad == "extra":
        (output / "extra").touch()
    if bad == "swap":
        path.write_bytes(b"{}")
    if bad == "cancel":
        app.cancel(key)
    if bad == "occupied":
        target.mkdir(parents=True)
    if bad == "auth":

        def revoked():
            raise Refused("revoked")

        app.export_current = revoked
    if bad in ("nonzero", "missing_exit"):
        app.db.execute("UPDATE analysis_run SET runtime_exit=?", (1 if bad == "nonzero" else None,))
    with pytest.raises((ValueError, OSError)):
        app.commit_draft(key)
    assert not list(app.listed())
    if bad in {"swap", "cancel", "nonzero", "missing_exit", "auth"}:
        assert not output.exists()
    if bad == "occupied":
        assert not list(target.iterdir())
    else:
        assert not target.exists()


@pytest.mark.parametrize("point", ["before_manifest", "synced", "renamed", "committed"])
def test_crash_recovery(app, tmp_path, monkeypatch, point):
    key, output, stage, target = prepare(app)
    original_write = drafts._write
    original_publish = drafts._publish

    def write(path, raw):
        if path.name == MANIFEST and point == "before_manifest":
            raise SystemExit()
        original_write(path, raw)

    def publish(staging, final):
        if point == "synced":
            raise SystemExit()
        original_publish(staging, final)
        if point == "renamed":
            raise SystemExit()

    with monkeypatch.context() as patch:
        patch.setattr(drafts, "_write", write)
        patch.setattr(drafts, "_publish", publish)
        if point == "committed":
            app.commit_draft(key)
        else:
            with pytest.raises(SystemExit):
                app.commit_draft(key)
    app.close()
    restored = OfflineDrafts(tmp_path, app.export_current)
    try:
        if point == "committed":
            assert list(restored.listed()) == [key]
            assert restored.run_fixture("a", None) == restored.read(key)
        else:
            assert not list(restored.listed())
            assert restored.row(key[0])["state"] == "interrupted"
            amount = restored.budget.get(key)["amount"]
            restored.reconcile(key, amount, SHA, "offline-reviewer")
            assert not target.exists() and not stage.exists()
            assert not list(restored.listed())
            with pytest.raises(Refused):
                restored.run_fixture("a", None)
    finally:
        restored.close()


def test_exact_decimal_and_unsubstantiated_counts(app):
    e = app.export_current()
    obj = answer(RUN_ID, e, empty=True)
    obj["evidence_refs"] = [{"fact_id": "fact_0001", "unit": "USD", "value": 210}]
    raw = canonical_json_bytes(obj)
    validate_and_render(e, RUN_ID, raw)
    with pytest.raises(Refused):
        validate_and_render(e, RUN_ID, raw.replace(b'"value":210', b'"value":210.0000000000000001'))
    for text in ("No.", "No anomalies. Eleven rejections confirmed.", "No anomalies. Twenty contracts."):
        obj["summary"] = text
        with pytest.raises(Refused):
            validate_and_render(e, RUN_ID, canonical_json_bytes(obj))


def test_reconcile_needs_original_proof(app, monkeypatch):
    key, _, _, target = prepare(app)
    publish = drafts._publish

    def interrupted(src, dst):
        publish(src, dst)
        raise OSError("commit unconfirmed")

    with monkeypatch.context() as patch:
        patch.setattr(drafts, "_publish", interrupted)
        with pytest.raises(OSError):
            app.commit_draft(key)
    amount = app.budget.get(key)["amount"]
    for cost, proof in ((amount + 1, SHA), (amount, "invalid")):
        with pytest.raises(Refused):
            app.reconcile(key, cost, proof, "offline-reviewer")
        assert target.exists()
    path = target / MANIFEST
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(Refused, match="manifest changed"):
        app.reconcile(key, amount, SHA, "offline-reviewer")
    assert target.exists() and app.row(key[0])["state"] == "interrupted"


def test_cancel_cleans_or_blocks(app, monkeypatch):
    key, output, stage, target = prepare(app)

    def full(*args):
        raise OSError("disk error")

    with monkeypatch.context() as patch:
        patch.setattr(drafts.shutil, "rmtree", full)
        app.cancel(key)
        app.tick(key)
        assert app.row(key[0])["state"] in ("cancelling", "interrupted")
    app.tick(key)
    assert not output.exists()
    assert app.row(key[0])["state"] == "cancelled"


def test_staging_link_is_not_a_draft_directory(app, tmp_path):
    key, output, stage, target = prepare(app)
    outside = tmp_path / "outside"
    outside.mkdir()
    target.parent.mkdir(parents=True)
    stage.parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(Refused):
        app.commit_draft(key)
    assert not list(outside.iterdir()) and not target.exists()
    assert app.row(key[0])["state"] == "interrupted"


def test_observed_contract_count_cannot_borrow_a_rejection(app):
    e = app.export_current()
    obj = answer(RUN_ID, e)
    f = next(f for f in e.facts if f["field"] == "rejection_stats.unique_contracts")
    item = obj["findings"][0]
    item["interpretation"] = f"{f['value']} 个合约"
    with pytest.raises(Refused):
        validate_and_render(e, RUN_ID, canonical_json_bytes(obj))
    item["evidence_refs"] = [{k: f[k] for k in ("fact_id", "unit", "value")}]
    validate_and_render(e, RUN_ID, canonical_json_bytes(obj))


def test_old_output_never_consumed_or_removed(app):
    rid = app.submit("existing")
    output, _, _ = app.paths((rid, 1))
    output.mkdir(parents=True)
    old = output / "result.json"
    old.write_bytes(b"preexisting")
    with pytest.raises(Refused, match="occupied task directory"):
        app.run_fixture("existing", answer)
    assert old.read_bytes() == b"preexisting" and app.budget.get((rid, 1)) is None


def test_deadline_after_rename_and_before_commit(app, monkeypatch):
    key, _, _, target = prepare(app)
    publish = drafts._publish

    def expired(src, dst):
        publish(src, dst)
        app.clock = lambda: app.row(key[0])["deadline"]

    monkeypatch.setattr(drafts, "_publish", expired)
    with pytest.raises(Refused):
        app.commit_draft(key)
    assert target.exists() and not list(app.listed())
    assert app.row(key[0])["state"] == "interrupted"


def test_interrupted_does_not_block_source_or_formal_files(app, tmp_path):
    key = app.start(app.submit("interrupted"))
    app.budget.send_once(key)
    app.cancel(key)
    app.clock = lambda: app.row(key[0])["deadline"]
    app.tick(key)
    assert app.row(key[0])["state"] == "interrupted"
    before = {p: p.read_bytes() for p in (tmp_path / "runtime").rglob("*") if p.is_file()}
    for i in range(10):
        queued = app.submit(f"queued-{i}")
        with pytest.raises(Refused):
            app.start(queued)
        assert app.export_current().snapshot_sha256 == app.row(key[0])["snapshot_sha256"]
    assert before == {p: p.read_bytes() for p in (tmp_path / "runtime").rglob("*") if p.is_file()}


@pytest.mark.parametrize("topic", ["MSFT put rejections", "AAPL call", "NVDA", "put", "港股正股"])
def test_account_count_cannot_be_relabelled_as_symbol_or_direction(app, topic):
    export = app.export_current()
    obj = answer(RUN_ID, export)
    obj["findings"][0]["topic"] = topic
    with pytest.raises(Refused, match="account count"):
        validate_and_render(export, RUN_ID, canonical_json_bytes(obj))
