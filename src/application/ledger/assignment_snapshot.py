"""Coherent single-transaction read-only ledger snapshot for assignment cash reserves."""

from __future__ import annotations

from contextlib import closing, nullcontext
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.portfolio_scope import portfolio_scope_id
from src.application.ledger.decision_snapshot import decision_state_snapshot_from_locked_rows
from src.application.ledger.event_codec import trade_event_application_payload
from src.application.ledger.read_only_evidence import open_position_query_repo
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.repository_core import with_sqlite_repo_writer_lock
from src.application.trades.inbox_authority import resolve_execution_inbox_path


def _is_missing_table_operational_error(exc: sqlite3.OperationalError) -> bool:
    return "no such table" in str(exc or "").lower()


def _read_ledger_db_identity_readonly(
    db_file: Path,
    conn: sqlite3.Connection,
) -> str:
    """True O(1) physical + structural identity token proving two reads hit the exact same ledger DB.

    Never scans ``trade_events`` (no ``COUNT(*)``): uses only file stat, SQLite 100-byte header,
    optional WAL head/tail signature, O(1) ``PRAGMA page_count``, and B-tree leftmost/rightmost
    rowid boundary seeks. Propagates all non-missing-table ``sqlite3.OperationalError``
    (e.g. exclusive lock or interrupt) instead of swallowing them into ``"unreadable"``.
    """
    try:
        resolved = db_file.resolve()
        st = resolved.stat()
        with resolved.open("rb") as fh:
            hdr = fh.read(100)
        if len(hdr) < 100 or not hdr.startswith(b"SQLite format 3\x00"):
            return "unreadable"
        wal_path = Path(f"{resolved}-wal")
        wal_sig: Any = None
        if wal_path.is_file():
            wst = wal_path.stat()
            with wal_path.open("rb") as wfh:
                wal_head = wfh.read(32)
                wal_tail = b""
                if wst.st_size > 32:
                    wfh.seek(max(32, wst.st_size - 64))
                    wal_tail = wfh.read(64)
            wal_sig = {
                "size": int(wst.st_size),
                "mtime_ns": int(wst.st_mtime_ns),
                "head": wal_head.hex(),
                "tail": wal_tail.hex(),
            }
    except OSError:
        return "unreadable"

    pc_row = conn.execute("PRAGMA page_count").fetchone()
    page_count = int(pc_row[0] or 0) if pc_row is not None else 0

    first_event: list[Any] | None = None
    last_event: list[Any] | None = None
    has_trade_events_table = True
    try:
        first_row = conn.execute(
            "SELECT rowid, event_id, event_json FROM trade_events ORDER BY rowid ASC LIMIT 1"
        ).fetchone()
        if first_row is not None:
            first_event = [
                int(first_row["rowid"]),
                str(first_row["event_id"] or ""),
                canonical_sha256(str(first_row["event_json"] or "")),
            ]
            last_row = conn.execute(
                "SELECT rowid, event_id, event_json FROM trade_events ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if last_row is not None:
                last_event = [
                    int(last_row["rowid"]),
                    str(last_row["event_id"] or ""),
                    canonical_sha256(str(last_row["event_json"] or "")),
                ]
    except sqlite3.OperationalError as exc:
        if not _is_missing_table_operational_error(exc):
            raise
        has_trade_events_table = False

    return canonical_sha256(
        {
            "path": str(resolved),
            "dev": int(st.st_dev),
            "ino": int(st.st_ino),
            "size": int(st.st_size),
            "mtime_ns": int(st.st_mtime_ns),
            "hdr_tail": hdr[16:100].hex(),
            "wal": wal_sig,
            "page_count": page_count,
            "has_trade_events_table": has_trade_events_table,
            "first_event": first_event,
            "last_event": last_event,
        }
    )


def _read_trade_source_inbox_state_fingerprint_readonly(
    db_file: Path,
    *,
    candidate: Any = None,
) -> str:
    """True O(1) mode=ro mutation token for sibling trade_intake_inbox SQLite (ZERO table scan).

    Reads only file stat metadata + SQLite 28-byte header (file_change_counter at bytes 24..27)
    and optional WAL header/tail bytes (32 + 64 bytes). Every SQLite commit increments
    file_change_counter (rollback mode) or mutates WAL size/header/tail (WAL mode), so
    unchanged inboxes verify in O(1) without scanning a single row while any commit, delete,
    or corruption immediately changes the token and forces full source-constraint re-read.
    """
    try:
        repo_obj = candidate if candidate is not None else SQLiteOptionPositionsRepository(db_file, initialize=False)
        inbox_path = Path(
            resolve_execution_inbox_path(
                repo_obj,
                db_file.with_name(db_file.name + ".trade_intake_inbox.sqlite3"),
            )
        ).resolve()
    except Exception:
        return "unreadable"
    if not inbox_path.is_file():
        return "missing"
    try:
        st = inbox_path.stat()
        with inbox_path.open("rb") as fh:
            hdr = fh.read(100)
        if len(hdr) < 28 or not hdr.startswith(b"SQLite format 3\x00"):
            return "unreadable"
        file_change_counter = int.from_bytes(hdr[24:28], "big")
        schema_cookie = int.from_bytes(hdr[40:44], "big")
        wal_path = Path(str(inbox_path) + "-wal")
        wal_sig: Any = None
        if wal_path.is_file():
            wst = wal_path.stat()
            with wal_path.open("rb") as wfh:
                wal_head = wfh.read(32)
                wal_tail = b""
                if wst.st_size > 32:
                    wfh.seek(max(32, wst.st_size - 64))
                    wal_tail = wfh.read(64)
            wal_sig = {
                "size": wst.st_size,
                "mtime_ns": wst.st_mtime_ns,
                "head": wal_head.hex(),
                "tail": wal_tail.hex(),
            }
        return canonical_sha256(
            {
                "ino": st.st_ino,
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "change_counter": file_change_counter,
                "schema_cookie": schema_cookie,
                "wal": wal_sig,
            }
        )
    except Exception:
        return "unreadable"


def read_ledger_generation_watermark_readonly(
    repo: Any,
    *,
    account: str,
) -> dict[str, Any]:
    """O(1) single-transaction mode=ro check of (source_generation, decision_input_generation).

    Used by per-symbol candidate checks so unchanged ledgers do not replay the entire
    trade_events history on every symbol, while any insert/update/delete or decision-input
    bump immediately triggers full re-verification.
    """
    account_norm = str(account or "").strip().lower()
    if not account_norm:
        raise ValueError("account is required")
    if isinstance(repo, (str, Path)):
        db_file = Path(repo).resolve()
    else:
        candidate = repo
        db_path = getattr(candidate, "db_path", None) or getattr(candidate, "path", None)
        if db_path is None:
            raise ValueError("ledger repository has no sqlite db_path")
        db_file = Path(db_path).resolve()
    if not db_file.is_file():
        raise FileNotFoundError(f"ledger sqlite database missing: {db_file}")

    uri = f"{db_file.as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        has_source_state = False
        source_generation = 0
        try:
            sg_row = conn.execute(
                "SELECT source_generation FROM position_projection_source_state WHERE singleton_id = 1"
            ).fetchone()
            if sg_row is not None and sg_row[0] is not None:
                source_generation = int(sg_row[0])
                has_source_state = True
        except sqlite3.OperationalError as exc:
            if not _is_missing_table_operational_error(exc):
                raise
            has_source_state = False

        decision_input_generation = 0
        try:
            dg_row = conn.execute(
                "SELECT generation FROM current_decision_input_generations WHERE account = ?",
                (account_norm,),
            ).fetchone()
            if dg_row is not None and dg_row[0] is not None:
                decision_input_generation = int(dg_row[0])
        except sqlite3.OperationalError as exc:
            if not _is_missing_table_operational_error(exc):
                raise
            decision_input_generation = 0

        lots_generation = 0
        projection_head_status = "missing"
        try:
            ph_row = conn.execute(
                "SELECT lots_generation, status FROM position_projection_heads WHERE account = ?",
                (account_norm,),
            ).fetchone()
            if ph_row is not None:
                lots_generation = int(ph_row[0] or 0)
                projection_head_status = str(ph_row[1] or "")
        except sqlite3.OperationalError as exc:
            if not _is_missing_table_operational_error(exc):
                raise
            projection_head_status = "missing"
        ledger_db_identity = _read_ledger_db_identity_readonly(db_file, conn)

    inbox_state_fingerprint = _read_trade_source_inbox_state_fingerprint_readonly(db_file)
    return {
        "source_generation": source_generation,
        "decision_input_generation": decision_input_generation,
        "lots_generation": lots_generation,
        "projection_head_status": projection_head_status,
        "has_source_state": has_source_state,
        "ledger_db_identity": ledger_db_identity,
        "inbox_state_fingerprint": inbox_state_fingerprint,
    }


def read_coherent_ledger_assignment_snapshot(
    repo: Any,
    *,
    account: str,
    as_of_ms: int | None = None,
    use_writer_lock: bool = True,
) -> dict[str, Any]:
    """Read (source_generation, decision_input_generation, trade_events, decision_state_fingerprint)
    inside ONE read-only SQLite transaction (?mode=ro, PRAGMA query_only=ON).

    Never creates, initializes, or repairs the ledger database.
    When use_writer_lock=False (e.g. strictly read-only queries on read-only paths),
    relies on SQLite's single-transaction MVCC snapshot without touching any lock file.
    """
    account_norm = str(account or "").strip().lower()
    if not account_norm:
        raise ValueError("account is required")
    if isinstance(repo, (str, Path)):
        db_file = Path(repo).resolve()
        candidate = None
    else:
        candidate = repo
        db_path = getattr(candidate, "db_path", None) or getattr(candidate, "path", None)
        if db_path is None:
            raise ValueError("ledger repository has no sqlite db_path")
        db_file = Path(db_path).resolve()
    if not db_file.is_file():
        raise FileNotFoundError(f"ledger sqlite database missing: {db_file}")

    reader = open_position_query_repo(db_file)
    effective_ms = (
        int(as_of_ms)
        if as_of_ms is not None
        else int(datetime.now(timezone.utc).timestamp() * 1000)
    )
    lock_ctx = (
        with_sqlite_repo_writer_lock(candidate)
        if (use_writer_lock and candidate is not None)
        else nullcontext()
    )

    with lock_ctx:
        uri = f"{db_file.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=15)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            source_generation = 0
            try:
                sg_row = conn.execute(
                    "SELECT source_generation FROM position_projection_source_state WHERE singleton_id = 1"
                ).fetchone()
                if sg_row is not None and sg_row[0] is not None:
                    source_generation = int(sg_row[0])
            except sqlite3.OperationalError as exc:
                if not _is_missing_table_operational_error(exc):
                    raise
                source_generation = 0

            decision_input_generation = 0
            try:
                dg_row = conn.execute(
                    "SELECT generation FROM current_decision_input_generations WHERE account = ?",
                    (account_norm,),
                ).fetchone()
                if dg_row is not None and dg_row[0] is not None:
                    decision_input_generation = int(dg_row[0])
            except sqlite3.OperationalError as exc:
                if not _is_missing_table_operational_error(exc):
                    raise
                decision_input_generation = 0

            lots_generation = 0
            projection_head_status = "missing"
            try:
                ph_row = conn.execute(
                    "SELECT lots_generation, status FROM position_projection_heads WHERE account = ?",
                    (account_norm,),
                ).fetchone()
                if ph_row is not None:
                    lots_generation = int(ph_row[0] or 0)
                    projection_head_status = str(ph_row[1] or "")
            except sqlite3.OperationalError as exc:
                if not _is_missing_table_operational_error(exc):
                    raise
                projection_head_status = "missing"
            ledger_db_identity = _read_ledger_db_identity_readonly(db_file, conn)

            raw_events = conn.execute(
                "SELECT event_json FROM trade_events WHERE lower(COALESCE(account, '')) = ? "
                "OR COALESCE(account, '') = '' ORDER BY trade_time_ms, event_id",
                (account_norm,),
            ).fetchall()
            trade_events = [
                trade_event_application_payload(json.loads(str(row["event_json"])))
                for row in raw_events
                if row["event_json"]
            ]

            decision_fingerprint: str | None = None
            snapshot_status: str | None = None
            decision_error: str | None = None
            decision_snapshot: dict[str, Any] | None = None
            inbox_state_fingerprint: str | None = None
            inbox_stable = False
            try:
                rows = reader.read_lifecycle_account_rows(account=account_norm, conn=conn)
                snapshot_repo = (
                    candidate
                    if candidate is not None and hasattr(candidate, "_read_account_decision_state_rows")
                    else SQLiteOptionPositionsRepository(db_file, initialize=False)
                )
                # Seqlock bracket around decision_state_snapshot_from_locked_rows:
                # Guarantees the inbox O(1) version token is strictly from the EXACT SAME inbox
                # state that produced trusted/decision_state_fingerprint. If inbox keeps mutating
                # across retries, fail closed (inbox_stable=False -> trusted=False).
                for _attempt in range(2):
                    tok_before = _read_trade_source_inbox_state_fingerprint_readonly(
                        db_file,
                        candidate=candidate,
                    )
                    decision_snapshot = decision_state_snapshot_from_locked_rows(
                        snapshot_repo,
                        rows,
                        account=account_norm,
                        portfolio_scope_id=portfolio_scope_id(account_norm),
                        source_observed_at=datetime.fromtimestamp(
                            effective_ms / 1000.0, tz=timezone.utc
                        ).isoformat(),
                        current_decision_now_ms=effective_ms,
                    )
                    tok_after = _read_trade_source_inbox_state_fingerprint_readonly(
                        db_file,
                        candidate=candidate,
                    )
                    if tok_before == tok_after and tok_after != "unreadable":
                        inbox_state_fingerprint = tok_after
                        inbox_stable = True
                        break
                    inbox_state_fingerprint = None
                    inbox_stable = False
                if not inbox_stable:
                    snapshot_status = "source_unstable"
                    decision_error = "trade_source_inbox_unstable"
                else:
                    snapshot_status = str(decision_snapshot.get("snapshot_status") or "") if isinstance(decision_snapshot, dict) else ""
                    decision_fingerprint = decision_snapshot.get("decision_state_fingerprint") if isinstance(decision_snapshot, dict) else None
            except Exception as exc:
                decision_snapshot = None
                decision_error = f"{type(exc).__name__}:{exc}"

    trusted = (
        decision_error is None
        and inbox_stable
        and snapshot_status == "trusted"
        and bool(str(decision_fingerprint or "").strip())
    )
    return {
        "account": account_norm,
        "trade_events": trade_events,
        "decision_snapshot": decision_snapshot,
        "snapshot_status": snapshot_status,
        "trusted": trusted,
        "error": decision_error,
        "ledger_watermark": {
            "source_generation": source_generation,
            "decision_input_generation": decision_input_generation,
            "lots_generation": lots_generation,
            "projection_head_status": projection_head_status,
            "decision_state_fingerprint": decision_fingerprint,
            "ledger_db_identity": ledger_db_identity,
            "inbox_state_fingerprint": inbox_state_fingerprint,
        },
    }


__all__ = [
    "read_coherent_ledger_assignment_snapshot",
    "read_ledger_generation_watermark_readonly",
]
