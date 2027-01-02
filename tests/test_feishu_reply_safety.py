from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.application.bot import host_store
from src.application.inbound import feishu_ws
from src.application.channels import feishu_transport
from tests.test_feishu_reply_recovery import recovery, _wait, _request


@pytest.fixture
def clock(monkeypatch):
    value = {"at": datetime.now(timezone.utc)}
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return value["at"] if tz else value["at"].replace(tzinfo=None)
    monkeypatch.setattr(host_store, "datetime", Clock)
    monkeypatch.setattr(feishu_ws, "datetime", Clock)
    monkeypatch.setattr(host_store, "utc_now_iso", lambda: value["at"].isoformat())
    return value


@pytest.mark.parametrize("age", [3599, 3600, 3601, 25 * 3600])
def test_public_serve_respects_finite_provider_window(recovery, clock, tmp_path, age):
    settings, store, envelope = recovery
    settings = replace(settings, config_key="us", allowed_senders="synthetic-user")
    provider = tmp_path / "finite-provider.sqlite3"
    with sqlite3.connect(provider) as conn:
        conn.execute("CREATE TABLE effects (uuid TEXT, at REAL, body TEXT)")
    calls = []
    def reply(**kwargs):
        kwargs["before_send"]()
        calls.append(_request(kwargs))
        now = clock["at"].timestamp()
        with sqlite3.connect(provider) as conn:
            previous = conn.execute("SELECT MAX(at) FROM effects WHERE uuid=?", (kwargs["uuid"],)).fetchone()[0]
            if previous is None or now - previous >= 3600:
                conn.execute("INSERT INTO effects VALUES (?, ?, ?)",
                             (kwargs["uuid"], now, json.dumps(kwargs["content"], sort_keys=True)))
        return {} if len(calls) == 1 else {"code": 0, "data": {"message_id": "synthetic-receipt"}}
    feishu_ws.serve_feishu_ws(settings, reply_fn=reply,
        start_client_fn=lambda **kw: _wait(lambda: store.list_replies()[0]["status"] == "retryable_failed"))
    first = store.list_replies()[0]
    clock["at"] += timedelta(seconds=age)
    expected = "delivered" if age < 3600 else "delivery_unknown"
    feishu_ws.serve_feishu_ws(settings, reply_fn=reply,
        start_client_fn=lambda **kw: _wait(lambda: store.list_replies()[0]["status"] == expected))
    row = store.list_replies()[0]
    assert row["replay_until"] == first["replay_until"]
    assert len(calls) == (2 if age < 3600 else 1)
    with sqlite3.connect(provider) as conn:
        assert conn.execute("SELECT COUNT(*) FROM effects").fetchone()[0] == 1
    if age >= 3600:
        assert row["status"] == "delivery_unknown"
        assert row["last_error"] == "delivery_outcome_unknown"
        assert row["payload_json"] == "{}"
        assert row["payload_sha256"] == first["payload_sha256"]
        assert store.claim_reply(channel="feishu") is None
        assert store.list_replies()[0] == row
    else:
        assert calls[0] == calls[1]


def test_explicit_rejection_can_retry_after_one_hour(recovery, clock):
    settings, store, _ = recovery
    assert not feishu_ws._retry_pending_feishu_reply(settings=settings,
        reply_fn=lambda **kw: {"code": 230001})["ok"]
    first = store.list_replies()[0]
    assert first["last_error"] == "retryable_delivery_error"
    clock["at"] += timedelta(seconds=3601)
    out = feishu_ws._retry_pending_feishu_reply(settings=settings,
        reply_fn=lambda **kw: {"code": 0, "data": {"message_id": "synthetic-receipt"}})
    assert out["ok"] is True
    assert store.list_replies()[0]["replay_until"] != first["replay_until"]


def test_later_explicit_rejection_cannot_erase_earlier_unknown(recovery, clock):
    settings, store, envelope = recovery
    feishu_ws._retry_pending_feishu_reply(settings=settings, reply_fn=lambda **kw: {})
    deadline = store.list_replies()[0]["replay_until"]
    clock["at"] += timedelta(seconds=31)
    feishu_ws._retry_pending_feishu_reply(settings=settings, reply_fn=lambda **kw: {"code": 230001})
    row = store.list_replies()[0]
    assert row["last_error"] == "delivery_outcome_unknown" and row["replay_until"] == deadline
    clock["at"] += timedelta(seconds=3570)
    assert store.claim_reply(channel="feishu") is None
    row = store.list_replies()[0]
    assert row["status"] == "delivery_unknown"
    assert row["last_error"] == "delivery_outcome_unknown"
    assert row["payload_json"] == "{}"
    assert row["payload_sha256"]


@pytest.mark.parametrize("outcome", ["failed", "delivered"])
def test_late_settlement_cannot_cancel_or_complete_new_claim(recovery, clock, outcome):
    _, store, envelope = recovery
    first = store.claim_reply(channel="feishu")
    clock["at"] += timedelta(seconds=301)
    second = host_store.BotHostStore(store.path).claim_reply(channel="feishu")
    assert second["attempt_count"] == 2
    before = store.list_replies()[0]
    if outcome == "failed":
        assert not store.mark_reply_failed(first["delivery_key"], retryable=True, error="old failure",
                                           attempt_count=first["attempt_count"], delivery_unknown=True)
    else:
        assert not store.mark_reply_delivered(first["delivery_key"], attempt_count=first["attempt_count"])
    assert store.list_replies()[0] == before
    assert store.claim_reply(channel="feishu") is None
    assert json.loads(store.list_replies()[0]["payload_json"]) == envelope
    assert store.mark_reply_delivered(second["delivery_key"], attempt_count=second["attempt_count"])
    assert store.list_replies()[0]["status"] == "delivered"


def test_unfenced_legacy_feishu_settlement_is_rejected(recovery):
    _, store, _ = recovery
    claim = store.claim_reply(channel="feishu")
    before = store.list_replies()
    assert not store.mark_reply_failed(claim["delivery_key"], retryable=True, error="legacy")
    assert not store.mark_reply_delivered(claim["delivery_key"])
    assert store.list_replies() == before


@pytest.mark.parametrize("status", ["retryable_failed", "delivering"])
def test_legacy_attempt_without_proven_window_is_retained(recovery, clock, status):
    _, store, envelope = recovery
    with sqlite3.connect(store.path) as conn:
        conn.execute("ALTER TABLE bot_reply_outbox DROP COLUMN replay_until")
        conn.execute("UPDATE bot_reply_outbox SET status=?, attempt_count=1, updated_at=?",
                     (status, (clock["at"] - timedelta(seconds=301)).isoformat()))
    assert store.claim_reply(channel="feishu") is None
    row = store.list_replies()[0]
    assert row["status"] == "delivery_unknown" and row["replay_until"] is None
    assert json.loads(row["payload_json"]) == envelope


def test_guard_rechecks_after_token_wait_and_prevents_post(recovery, clock, monkeypatch):
    settings, store, envelope = recovery
    feishu_ws._retry_pending_feishu_reply(settings=settings, reply_fn=lambda **kw: {})
    clock["at"] += timedelta(seconds=3599)
    posts = []
    def token_wait(app_id, app_secret, fn):
        clock["at"] += timedelta(seconds=2)
        return fn("synthetic-token")
    monkeypatch.setattr(feishu_transport, "with_tenant_token_retry", token_wait)
    def transport(**kwargs):
        return feishu_transport.reply_message(**kwargs, http_json_fn=lambda *a, **kw: posts.append((a, kw)))
    out = feishu_ws._retry_pending_feishu_reply(settings=settings, reply_fn=transport)
    assert not out["ok"] and posts == []
    row = store.list_replies()[0]
    assert row["status"] == "delivery_unknown"
    assert row["last_error"] == "delivery_outcome_unknown"
    assert row["payload_json"] == "{}"
    assert row["payload_sha256"]


def test_wall_clock_rollback_does_not_extend_send_guard(recovery, clock, monkeypatch):
    _, store, _ = recovery
    record = store.claim_reply(channel="feishu")
    now = time.monotonic()
    monkeypatch.setattr(feishu_ws.time, "monotonic", lambda: now)
    guard = feishu_ws._reply_send_guard(record)
    clock["at"] -= timedelta(hours=2)
    monkeypatch.setattr(feishu_ws.time, "monotonic", lambda: now + 3601)
    with pytest.raises(feishu_ws.FeishuPermanentError):
        guard()


def test_unknown_fallback_retries_only_selected_identity(recovery, clock):
    settings, store, _ = recovery
    calls = []
    def reply(**kwargs):
        calls.append(_request(kwargs))
        if len(calls) == 1:
            raise feishu_ws.FeishuPermanentError("synthetic card rejection", code=230001)
        return {} if len(calls) == 2 else {"code": 0, "data": {"message_id": "synthetic-text"}}
    feishu_ws._retry_pending_feishu_reply(settings=settings, reply_fn=reply)
    assert json.loads(store.list_replies()[0]["payload_json"])["fallback_selected"] is True
    clock["at"] += timedelta(seconds=31)
    assert feishu_ws._retry_pending_feishu_reply(settings=settings, reply_fn=reply)["ok"]
    assert calls[1] == calls[2] and calls[1]["uuid"] == "feishu:synthetic:fallback"


def test_prior_unknown_card_does_not_start_new_fallback_identity(recovery, clock):
    settings, store, _ = recovery
    feishu_ws._retry_pending_feishu_reply(settings=settings, reply_fn=lambda **kw: {})
    clock["at"] += timedelta(seconds=31)
    calls = []
    def reply(**kwargs):
        calls.append(_request(kwargs))
        raise feishu_ws.FeishuPermanentError("synthetic card rejection", code=230001)
    feishu_ws._retry_pending_feishu_reply(settings=settings, reply_fn=reply)
    assert len(calls) == 1 and calls[0]["uuid"] == "feishu:synthetic"
    assert store.list_replies()[0]["status"] == "delivery_unknown"


def test_reply_http_attempts_are_owned_by_outbox(monkeypatch):
    calls = []
    monkeypatch.setattr(feishu_transport, "with_tenant_token_retry", lambda a, b, fn: fn("synthetic-token"))
    feishu_transport.reply_message(app_id="synthetic", app_secret="synthetic", message_id="synthetic",
                            text="合成", http_json_fn=lambda *a, **kw: calls.append(kw) or {"code": 0})
    assert calls[0]["retry_max_attempts"] == 1


_ACTOR_READY_TIMEOUT = 30.0
_ACTOR_BUSINESS_TIMEOUT = 3.0
_ACTOR_FINISH_TIMEOUT = 12.0
_ACTOR_COORD_TIMEOUT = 35.0

_ACTOR = '''
import json, sys, time
from pathlib import Path
from src.application.bot.host_store import BotHostStore
folder, name, mode, go_file = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
coord_timeout = float(sys.argv[5]) if len(sys.argv) > 5 else 35.0
def wait(file):
    end = time.monotonic() + coord_timeout
    while not (folder / file).exists():
        if time.monotonic() > end: raise TimeoutError(f"synthetic coordinator waiting for {file}")
        time.sleep(.01)
def mark_ready():
    loaded = {
        "feishu_ws": hasattr(sys.modules.get("src.application.inbound.feishu_ws"), "_retry_pending_feishu_reply"),
        "config_scope": hasattr(sys.modules.get("src.application.bot.config_scope"), "resolve_replay_authorization"),
    }
    tmp = folder / (name + ".ready.tmp")
    tmp.write_text(json.dumps(loaded))
    tmp.replace(folder / (name + ".ready"))
store = BotHostStore(folder / "host.sqlite3")
if mode == "claim":
    mark_ready()
    wait(go_file)
    out = store.claim_reply(channel="feishu")
else:
    from src.application.bot import config_scope as _config_scope
    from src.application.inbound import feishu_ws as f
    settings = f.FeishuWsSettings(
        audit_db=str(store.path), config_key="us", allowed_senders="synthetic-user",
        app_id="synthetic-app", app_secret="synthetic")
    def reply(**kw):
        (folder / (name + ".entered")).write_text("entered")
        wait(name + ".release")
        kw["before_send"]()
        if mode == "failed": raise f.FeishuTransientError("synthetic late failure")
        return {"code": 0, "data": {"message_id": "synthetic-" + name}}
    mark_ready()
    wait(go_file)
    out = f._retry_pending_feishu_reply(settings=settings, reply_fn=reply)
(folder / (name + ".json")).write_text(json.dumps(out))
'''


def _stream_text(data: bytes | str | None) -> str:
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace").strip()
    return (data or "").strip()


def _actor_status(name: str, proc: subprocess.Popen) -> str:
    rc = proc.poll()
    if rc is None:
        return f"actor={name} pid={proc.pid} state=running"
    try:
        out, err = proc.communicate(timeout=1)
        out_text, err_text = _stream_text(out), _stream_text(err)
    except Exception as exc:
        out_text, err_text = "", f"<failed to read output: {exc}>"
    parts = [f"actor={name} pid={proc.pid} state=exited returncode={rc}"]
    if out_text:
        parts.append(f"stdout={out_text!r}")
    if err_text:
        parts.append(f"stderr={err_text!r}")
    return " ".join(parts)


def _spawn_actor(folder: Path, name: str, mode: str, *, go_file: str) -> subprocess.Popen:
    cmd = [sys.executable, *(["-B"] if sys.dont_write_bytecode else []),
           "-c", _ACTOR, str(folder), name, mode, go_file, str(_ACTOR_COORD_TIMEOUT)]
    return subprocess.Popen(cmd, cwd=Path(feishu_ws.__file__).resolve().parents[3],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _wait_for_actors(predicate, *, procs: dict[str, subprocess.Popen], stage: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        exited = [name for name, proc in procs.items() if proc.poll() is not None]
        if exited:
            details = "; ".join(_actor_status(name, proc) for name, proc in procs.items())
            raise AssertionError(f"actor exited unexpectedly during {stage} (exited={','.join(exited)}): {details}")
        if predicate():
            return
        if time.monotonic() >= deadline:
            details = "; ".join(_actor_status(name, proc) for name, proc in procs.items())
            raise AssertionError(f"timed out waiting for {stage} after {timeout:.2f}s: {details}")
        time.sleep(0.01)


def _finish_actor(proc: subprocess.Popen, *, name: str) -> None:
    try:
        out, err = proc.communicate(timeout=_ACTOR_FINISH_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(
            f"actor={name} pid={proc.pid} timed out waiting to exit after {_ACTOR_FINISH_TIMEOUT:.2f}s "
            f"(stdout={_stream_text(exc.output)!r} stderr={_stream_text(exc.stderr)!r})"
        ) from exc
    if proc.returncode != 0:
        raise AssertionError(
            f"actor={name} pid={proc.pid} exited with returncode={proc.returncode} "
            f"(stdout={_stream_text(out)!r} stderr={_stream_text(err)!r})"
        )


def _cleanup_actors(procs: list[subprocess.Popen]) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate(timeout=5)


@pytest.mark.parametrize("late_outcome", ["failed", "confirmed"])
def test_two_processes_reject_old_settlement_and_third_claim(recovery, tmp_path, late_outcome):
    _, store, _ = recovery
    procs: list[subprocess.Popen] = []
    def spawn(name: str, mode: str, go_file: str) -> subprocess.Popen:
        proc = _spawn_actor(tmp_path, name, mode, go_file=go_file)
        procs.append(proc)
        return proc
    try:
        first = spawn("A", late_outcome, "A.go")
        second = spawn("B", "confirmed", "B.go")
        actors = {"A": first, "B": second}
        _wait_for_actors(
            lambda: (tmp_path / "A.ready").exists() and (tmp_path / "B.ready").exists(),
            procs=actors, stage="A.ready and B.ready", timeout=_ACTOR_READY_TIMEOUT,
        )
        assert json.loads((tmp_path / "A.ready").read_text()) == {"feishu_ws": True, "config_scope": True}
        assert json.loads((tmp_path / "B.ready").read_text()) == {"feishu_ws": True, "config_scope": True}
        (tmp_path / "A.go").write_text("go")
        _wait_for_actors(
            lambda: (tmp_path / "A.entered").exists(),
            procs=actors, stage="A.entered", timeout=_ACTOR_BUSINESS_TIMEOUT,
        )
        assert not (tmp_path / "B.entered").exists()
        with sqlite3.connect(store.path) as conn:
            conn.execute("UPDATE bot_reply_outbox SET updated_at=?",
                         ((datetime.now(timezone.utc) - timedelta(seconds=301)).isoformat(),))
        (tmp_path / "B.go").write_text("go")
        _wait_for_actors(
            lambda: (tmp_path / "B.entered").exists(),
            procs=actors, stage="B.entered", timeout=_ACTOR_BUSINESS_TIMEOUT,
        )
        before = store.list_replies()[0]
        assert before["attempt_count"] == 2 and before["status"] == "delivering"
        (tmp_path / "A.release").write_text("release")
        _finish_actor(first, name="A")
        assert store.list_replies()[0] == before
        assert store.claim_reply(channel="feishu") is None
        (tmp_path / "B.release").write_text("release")
        _finish_actor(second, name="B")
        assert store.list_replies()[0]["status"] == "delivered"
    finally:
        _cleanup_actors(procs)


def test_four_processes_have_one_fresh_claim_winner(recovery, tmp_path):
    _, store, _ = recovery
    procs = [_spawn_actor(tmp_path, str(n), "claim", go_file="go") for n in range(4)]
    actors = {str(n): proc for n, proc in enumerate(procs)}
    try:
        _wait_for_actors(
            lambda: all((tmp_path / f"{n}.ready").exists() for n in range(4)),
            procs=actors, stage="0..3.ready", timeout=_ACTOR_READY_TIMEOUT,
        )
        for n in range(4):
            assert json.loads((tmp_path / f"{n}.ready").read_text()) == {"feishu_ws": False, "config_scope": False}
        (tmp_path / "go").write_text("go")
        for n, proc in enumerate(procs):
            _finish_actor(proc, name=str(n))
        rows = [json.loads((tmp_path / f"{n}.json").read_text()) for n in range(4)]
        assert sum(row is not None for row in rows) == 1
        assert store.list_replies()[0]["attempt_count"] == 1
    finally:
        _cleanup_actors(procs)


@pytest.mark.parametrize(
    ("actor", "stage", "code", "expected_rc", "expected_output"),
    [
        ("A", "A.ready", "import sys; sys.stderr.write('synthetic actor boom\\n'); sys.exit(7)", 7, "synthetic actor boom"),
        ("B", "B.entered", "print('early-exit')", 0, "early-exit"),
    ],
)
def test_wait_for_actors_reports_unexpected_exit_on_first_poll(
    actor, stage, code, expected_rc, expected_output,
):
    proc = subprocess.Popen(
        [sys.executable, *(["-B"] if sys.dont_write_bytecode else []), "-c", code],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        proc.wait(timeout=10)
        with pytest.raises(AssertionError) as exc:
            _wait_for_actors(lambda: False, procs={actor: proc}, stage=stage, timeout=0.0)
        msg = str(exc.value)
        assert f"exited unexpectedly during {stage}" in msg
        assert f"actor={actor}" in msg
        assert f"returncode={expected_rc}" in msg
        assert expected_output in msg
    finally:
        _cleanup_actors([proc])


def test_actor_diagnostics_cover_running_timeout_and_nonzero_finish():
    hung = subprocess.Popen(
        [sys.executable, *(["-B"] if sys.dont_write_bytecode else []), "-c", "import time; time.sleep(5)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    failed = subprocess.Popen(
        [sys.executable, *(["-B"] if sys.dont_write_bytecode else []), "-c",
         "import sys; sys.stderr.write('finish boom\\n'); sys.exit(9)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        with pytest.raises(AssertionError) as timeout_exc:
            _wait_for_actors(lambda: False, procs={"C": hung}, stage="C.entered", timeout=0.0)
        timeout_msg = str(timeout_exc.value)
        assert "timed out waiting for C.entered" in timeout_msg
        assert "actor=C" in timeout_msg and "state=running" in timeout_msg
        with pytest.raises(AssertionError) as finish_exc:
            _finish_actor(failed, name="D")
        finish_msg = str(finish_exc.value)
        assert "actor=D" in finish_msg and "returncode=9" in finish_msg and "finish boom" in finish_msg
    finally:
        _cleanup_actors([hung, failed])
