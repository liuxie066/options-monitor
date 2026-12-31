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


def test_warm_readiness_rejects_legacy_copilot_tables(tmp_path):
    store = _host(tmp_path)
    assert not store.is_cancel_requested("run")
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


def test_builtin_plugin_availability_checks_local_tree_without_external_store(tmp_path):
    for plugin_id in plugin_runtime.PLUGINS:
        assert plugin_runtime.builtin_plugin_available(plugin_id) is True
    assert not hasattr(plugin_runtime, "plugin_store")
    assert not hasattr(plugin_runtime, "source_plugin_store")
    assert not hasattr(plugin_runtime, "read_managed_plugin")
    assert not hasattr(plugin_runtime, "read_source_plugin")
    assert plugin_runtime.builtin_plugin_available("feishu", repo_root=tmp_path) is False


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
