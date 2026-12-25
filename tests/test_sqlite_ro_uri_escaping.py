from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from src.application.agent_tools.healthcheck_impl import (
    _read_pending_store_status,
    _read_recent_feishu_audit,
)
from src.application.ledger.store_resolution import _sqlite_counts
from src.application.quality.service import OMQualityService
from src.application.research.storage_baseline import _query_sqlite_copy


def _seed_sqlite(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE inbound_command_audit (id INTEGER PRIMARY KEY, channel TEXT, created_at TEXT)"
        )
        conn.execute(
            "INSERT INTO inbound_command_audit VALUES (1, 'feishu', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "CREATE TABLE inbound_pending_operations (id INTEGER PRIMARY KEY, status TEXT)"
        )
        conn.execute("INSERT INTO inbound_pending_operations VALUES (1, 'previewed')")
        conn.execute("CREATE TABLE trade_events (id INTEGER PRIMARY KEY, raw_json TEXT)")
        conn.execute("INSERT INTO trade_events VALUES (1, '{}')")
        conn.execute("CREATE TABLE position_lots (id INTEGER PRIMARY KEY, fields_json TEXT)")
        conn.execute("INSERT INTO position_lots VALUES (1, '{}')")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("dirname", "filename"),
    [
        ("dir#1", "test#db.sqlite3"),
        ("dir_q", "test?v=1.sqlite3"),
        ("dir#1", "db?v=1.sqlite3"),
    ],
)
@pytest.mark.parametrize("use_relative", [False, True])
def test_readonly_sqlite_uri_escapes_hash_and_question_mark_on_existing_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dirname: str,
    filename: str,
    use_relative: bool,
) -> None:
    db_abs = tmp_path / dirname / filename
    _seed_sqlite(db_abs)
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))

    if use_relative:
        monkeypatch.chdir(tmp_path)
        target = Path(dirname) / filename
    else:
        target = db_abs

    audit = _read_recent_feishu_audit(target, limit=5)
    assert audit["audit_table_present"] is True
    assert audit["recent_count"] == 1

    pending = _read_pending_store_status(target)
    assert pending["readable"] is True
    assert pending["table_present"] is True
    assert pending["previewed_count"] == 1

    assert _sqlite_counts(target) == (1, 1)

    svc = OMQualityService(ledger_probe_path=target)
    if use_relative:
        # Also verify un-resolved relative ledger_probe_path (e.g. monkeypatched in tests)
        svc.ledger_probe_path = target
    rev = svc._ledger_revision()
    assert isinstance(rev, str) and len(rev) == 64

    baseline = _query_sqlite_copy(target)
    counts = {
        row["table"]: row["row_count"]
        for row in baseline["tables"]
        if row["table"] in ("trade_events", "position_lots")
    }
    assert counts == {"trade_events": 1, "position_lots": 1}

    after = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert after == before


@pytest.mark.parametrize(
    ("dirname", "filename"),
    [
        ("dir#1", "missing#db.sqlite3"),
        ("dir_q", "missing?v=1.sqlite3"),
        ("dir#1", "missing?v=1.sqlite3"),
    ],
)
def test_readonly_sqlite_uri_missing_db_never_creates_truncated_file(
    tmp_path: Path,
    dirname: str,
    filename: str,
) -> None:
    target = tmp_path / dirname / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))

    audit = _read_recent_feishu_audit(target, limit=5)
    assert audit["audit_table_present"] is None
    assert "error" in audit

    pending = _read_pending_store_status(target)
    assert pending["readable"] is False
    assert "error" in pending

    assert _sqlite_counts(target) == (None, None)

    svc = OMQualityService(ledger_probe_path=target)
    assert svc._ledger_revision() is None

    with pytest.raises(sqlite3.OperationalError):
        _query_sqlite_copy(target)

    after = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert after == before


def test_quality_service_ledger_revision_handles_none_probe_path(tmp_path: Path) -> None:
    svc = OMQualityService(ledger_probe_path=tmp_path / "unused.sqlite3")
    svc.ledger_probe_path = None  # type: ignore[assignment]
    assert svc._ledger_revision() is None
