import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from src.application import plugin_runtime
from src.application.bot import migration
from src.application.bot.control.audit import InboundAuditStore
from src.application.bot.control.config_loader import load_bot_config
from src.application.bot.host_store import BotHostStore


def _host(tmp_path):
    store = BotHostStore(tmp_path / "host.sqlite3")
    store._ensure_schema()
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute(
            """INSERT INTO bot_runs(run_id, request_id, contract_id, status, events_json, started_at)
               VALUES ('run', 'req', 'contract', 'running', '[]', '2026-12-07')"""
        )
    return store


def test_warm_cancel_check_opens_no_sqlite_connections(tmp_path, monkeypatch):
    store = _host(tmp_path)
    reader = BotHostStore(store.path)
    assert not reader.is_cancel_requested("run")

    def forbid_connect(*args, **kwargs):
        pytest.fail("the unchanged database should require no SQLite connection")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", forbid_connect)
        for _ in range(100):
            assert not reader.is_cancel_requested("run")

    assert store.request_cancel("run")
    assert reader.is_cancel_requested("run")


def test_cancel_waits_for_short_writer_contention(tmp_path, monkeypatch):
    store = _host(tmp_path)
    reached_writer = threading.Event()
    connect = store._connect

    def traced_connect(**kwargs):
        conn = connect(**kwargs)
        conn.set_trace_callback(
            lambda sql: reached_writer.set() if sql == "BEGIN IMMEDIATE" else None
        )
        return conn

    monkeypatch.setattr(store, "_connect", traced_connect)
    with ThreadPoolExecutor(max_workers=1) as executor, closing(sqlite3.connect(store.path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        future = executor.submit(store.request_cancel, "run")
        try:
            assert reached_writer.wait(2)
            assert not future.done()
        finally:
            writer.rollback()
        assert future.result(timeout=2)
    assert store.claim_admission_decision("run", "commit") == "cancel"


@pytest.mark.parametrize("wal", [False, True])
def test_cancel_observes_external_commit_and_ignores_rollback(tmp_path, wal):
    store = _host(tmp_path)
    with closing(sqlite3.connect(store.path)) as writer:
        if wal:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        assert not store.is_cancel_requested("run")
        assert store.request_cancel("run", connection=writer)
        writer.rollback()
        assert not store.is_cancel_requested("run")
        subprocess.run(
            [sys.executable, "-c", "import sqlite3,sys; "
             "conn=sqlite3.connect(sys.argv[1]); "
             "conn.execute('UPDATE bot_runs SET cancel_requested=1'); conn.commit(); conn.close()",
             str(store.path)],
            check=True,
        )
        assert store.is_cancel_requested("run")


def test_warm_readiness_rechecks_manifest_and_database_identity(tmp_path):
    store = _host(tmp_path)
    with closing(sqlite3.connect(store.path)) as conn, conn:
        conn.execute(f"CREATE TABLE {migration.MARKER}(version TEXT, database_id TEXT)")
        conn.execute(f"INSERT INTO {migration.MARKER} VALUES (?, 'good')", (migration.VERSION,))
    manifest = tmp_path / "bot-migration.json"
    contents = {
        "database": str(store.path),
        "backup": str(store.path.with_name("host.sqlite3.pre-bot.sqlite3")),
        "version": migration.VERSION,
        "status": "complete",
        "database_id": "good",
    }
    manifest.write_text(json.dumps(contents))
    assert not store.is_cancel_requested("run")
    assert not store.is_cancel_requested("run")

    manifest.write_text(json.dumps({**contents, "database_id": "fake"}))
    with pytest.raises(ValueError, match="identity mismatch"):
        store.is_cancel_requested("run")
    manifest.unlink()
    with pytest.raises(ValueError, match="manifest missing"):
        store.is_cancel_requested("run")
    manifest.write_text(json.dumps(contents))
    replacement = tmp_path / "replacement.sqlite3"
    with closing(sqlite3.connect(replacement)) as conn:
        conn.execute("CREATE TABLE copilot_runs(value TEXT)")
    replacement.replace(store.path)
    with pytest.raises(ValueError, match="Legacy Copilot"):
        store.is_cancel_requested("run")


def test_schema_initialization_reused_and_rechecked_after_replacement(tmp_path, monkeypatch):
    host = _host(tmp_path)
    audit = InboundAuditStore(host.path)
    audit._ensure_schema()
    host._ensure_schema()

    def forbid_connect(*args, **kwargs):
        pytest.fail("the verified schema should require no initialization")

    with monkeypatch.context() as patch:
        patch.setattr(BotHostStore, "_connect", forbid_connect)
        patch.setattr(InboundAuditStore, "_connect", forbid_connect)
        BotHostStore(host.path)._ensure_schema()
        InboundAuditStore(host.path)._ensure_schema()

    replacement = tmp_path / "replacement.sqlite3"
    with closing(sqlite3.connect(replacement)) as conn:
        conn.execute("CREATE TABLE sentinel(value TEXT)")
    replacement.replace(host.path)
    assert host.run_record("run") is None
    assert audit.list_recent() == []


def test_audit_schema_cache_reinitializes_truncated_or_recycled_inode_db(tmp_path):
    audit_path = tmp_path / "inbound_control.sqlite3"
    audit = InboundAuditStore(audit_path)
    assert audit.list_recent() == []

    # Simulate an OS inode-recycling collision where the same path & inode now
    # holds an empty file (0 bytes) or a newly initialized DB with a different schema.
    audit_path.write_bytes(b"")
    assert audit.list_recent() == []

    with closing(sqlite3.connect(audit_path)) as conn, conn:
        conn.execute("DROP TABLE inbound_command_audit")
    assert audit.list_recent() == []


@pytest.mark.parametrize("source", [False, True])
def test_warm_plugin_checks_names_file_metadata_and_receipt(tmp_path, monkeypatch, source):
    plugin_id = "feishu"
    item = plugin_runtime.PLUGINS[plugin_id]
    (tmp_path / "VERSION").write_text("1.0.0")
    store_fn = plugin_runtime.source_plugin_store if source else plugin_runtime.plugin_store
    read = plugin_runtime.read_source_plugin if source else plugin_runtime.read_managed_plugin
    target = store_fn(tmp_path) / plugin_id
    module_name = f"{item['module']}/__init__.py"
    module = target / "site" / module_name
    module.parent.mkdir(parents=True)
    module.write_bytes(b"good")
    files = {module_name: hashlib.sha256(b"good").hexdigest()}
    if source:
        metadata = target / "site" / "om_feishu_channel_plugin-1.0.0.dist-info" / "METADATA"
        metadata.parent.mkdir()
        metadata.write_text("Name: om-feishu-channel-plugin\nVersion: 1.0.0\n")
        files[metadata.relative_to(target / "site").as_posix()] = hashlib.sha256(metadata.read_bytes()).hexdigest()
        tested_file = module
        extra = {"source_sha256": "a" * 64}
    else:
        tested_file = target / "dependencies" / "sdk.py"
        tested_file.parent.mkdir()
        tested_file.write_bytes(b"good")
        extra = {"wheel_sha256": "a" * 64, "om_version": "1.0.0", "repo_root": str(tmp_path),
                 "module": item["module"], "dependency_files": {"sdk.py": files[module_name]}}
    receipt_path = target / "receipt.json"
    receipt = {"schema_version": 1, "plugin_id": plugin_id, "version": "1.0.0",
               "distribution": item["distribution"], "files": files, **extra}
    receipt_path.write_text(json.dumps(receipt))
    assert read(tmp_path, plugin_id) == receipt

    def forbid_hash(*args, **kwargs):
        pytest.fail("unchanged verified files should require no hashing")

    with monkeypatch.context() as patch:
        patch.setattr(hashlib, "file_digest", forbid_hash)
        returned = read(tmp_path, plugin_id)
        returned["files"].clear()
        assert read(tmp_path, plugin_id) == receipt

    unexpected = tested_file.with_name("unexpected.py")
    unexpected.touch()
    with pytest.raises(ValueError, match="unlisted"):
        read(tmp_path, plugin_id)
    unexpected.unlink()
    original = tested_file.stat()
    tested_file.write_bytes(b"evil")
    os.utime(tested_file, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(ValueError, match="inventory mismatch"):
        read(tmp_path, plugin_id)


def test_bot_config_cache_keeps_current_authority_and_returns_a_copy(tmp_path):
    path = tmp_path / "config.bot.json"
    path.write_text('{"channels":{"feishu":{"receive_enabled":true}}}')
    _, first = load_bot_config(config_path=path)
    first["channels"]["feishu"]["receive_enabled"] = False
    _, second = load_bot_config(config_path=path)
    assert second["channels"]["feishu"]["receive_enabled"] is True
    replacement = path.with_suffix(".new")
    replacement.write_text('{"channels":{"feishu":{"receive_enabled":false}}}')
    replacement.replace(path)
    _, latest = load_bot_config(config_path=path)
    assert latest["channels"]["feishu"]["receive_enabled"] is False
    path.unlink()
    assert load_bot_config(config_path=path, missing_ok=True) == (path, {})
