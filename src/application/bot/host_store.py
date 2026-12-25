from __future__ import annotations

import json
import sqlite3
import stat
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from math import isfinite
from pathlib import Path
from typing import Any, Callable, NamedTuple

from src.application.bot.contracts import (
    AppEvent,
    AppResult,
    ExecutionContract,
    contract_to_payload,
    new_id,
    utc_now_iso,
)
from src.application.bot.host_schema import (
    REPLY_PAYLOAD_CLEANUP_CONDITION as _REPLY_PAYLOAD_CLEANUP_CONDITION,
    UNKNOWN_DELIVERY_TTL_SECONDS,
    _minimal_expiry_authorization_json,
    canonical_reply_payload_sha256,
    compute_unknown_delivery_expiry,
    effective_reply_payload_expiry,
    ensure_host_schema,
    has_expired_reply_payloads as _has_expired_reply_payloads,
    is_valid_payload_sha256,
    scrub_terminal_replies as _scrub_terminal_replies,
    verify_reply_payload_integrity,
)
from src.infrastructure.private_storage import (
    PRIVATE_DIRECTORY_MODE,
    PRIVATE_FILE_MODE,
    connect_private_sqlite,
    private_path,
    validate_private_sqlite_target,
)


_LEGACY_TABLES = (
    "copilot_sessions",
    "copilot_session_runs",
    "copilot_runs",
    "copilot_reply_outbox",
    "copilot_lane_leases",
)
_readiness_cache = threading.local()
_FileState = tuple[int, int, int, int, int, int]


class _ReadinessState(NamedTuple):
    database: _FileState | None
    journal: _FileState | None
    wal: _FileState | None
    shm: _FileState | None
    directory: _FileState | None

    @property
    def cacheable(self) -> bool:
        return self.journal is None and self.wal is None


def _file_state(path: Path) -> _FileState | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _readiness_state(path: Path) -> _ReadinessState:
    return _ReadinessState(
        _file_state(path),
        _file_state(Path(f"{path}-journal")),
        _file_state(Path(f"{path}-wal")),
        _file_state(Path(f"{path}-shm")),
        _file_state(path.parent),
    )


def _connect_bot_probe(
    path: Path, state: _ReadinessState, connect: Callable[[], sqlite3.Connection], *, timeout: float = 1,
) -> sqlite3.Connection:
    database, journal, wal, shm, directory = state
    if (
        directory is not None
        and directory[2] == (stat.S_IFDIR | PRIVATE_DIRECTORY_MODE)
        and database is not None
        and all(
            entry is None or entry[2] == (stat.S_IFREG | PRIVATE_FILE_MODE)
            for entry in (database, journal, wal, shm)
        )
    ):
        return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=timeout)
    return connect()


@contextmanager
def _read_db(path: Path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Bot database must be an existing regular file")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        yield conn
    finally:
        conn.close()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _bot_readiness(
    target: Path, state: _ReadinessState, *, connect: Callable[[], sqlite3.Connection] | None,
) -> tuple[int, bool] | None:
    cached = getattr(_readiness_cache, "last", None)
    key = (target, state, connect is not None)
    if cached is not None and cached[0] == key:
        return cached[1]
    if state.database is None:
        return None
    with (closing(connect()) if connect is not None else _read_db(target)) as conn:
        conn.execute("PRAGMA query_only=ON")
        names = _tables(conn)
        if names.intersection(_LEGACY_TABLES):
            raise ValueError("Legacy Copilot tables found in Bot database")
        result = (conn.execute("PRAGMA schema_version").fetchone()[0], "bot_runs" in names)
    if state.cacheable and _readiness_state(target) == state:
        _readiness_cache.last = (key, result)
    return result


def assert_bot_ready(path: str | Path, *, connect: Callable[[], sqlite3.Connection] | None = None) -> None:
    target = private_path(path)
    _bot_readiness(target, _readiness_state(target), connect=connect)


REPLY_DELIVERY_LEASE_SECONDS = 300
REPLY_CAPABILITY_TTL_SECONDS = 24 * 60 * 60
FEISHU_REPLY_REPLAY_SECONDS = 60 * 60
REPLY_OUTCOME_UNKNOWN = "delivery_outcome_unknown"
_schema_versions: dict[Path, tuple[int, int, int]] = {}
_AUTH_CONFLICT_KEYS = (
    "channel",
    "sender_id",
    "conversation_id",
    "message_id",
    "scope",
    "transport_identity",
    "destination",
    "binding_generation",
)


class ReplyPayloadConflictError(ValueError):
    """Explicit conflict when the same delivery_key is reused with mismatched payload, channel, target, or authority."""

    code = "REPLY_PAYLOAD_CONFLICT"

    def __init__(self, message: str = "REPLY_PAYLOAD_CONFLICT") -> None:
        super().__init__(message)


@lru_cache(maxsize=256)
def _cancel_checks(path: Path, run_id: str) -> dict[str, tuple[_ReadinessState, bool]]:
    return {}


class BotHostStore:
    def __init__(self, path: str | Path) -> None:
        self.path = private_path(path)

    def chat_messages(self, session_key: str) -> list[dict]:
        self._ensure_schema()
        with self._connect() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_chat_context'").fetchone():
                return []
            row = conn.execute('SELECT messages_json FROM bot_chat_context WHERE session_key=?', (session_key,)).fetchone()
        if row is None:
            return []
        value = json.loads(row[0])
        if not isinstance(value, list) or any(not isinstance(m, dict) or m.get('role') not in {'user','assistant'} or not isinstance(m.get('content'), str) for m in value):
            raise ValueError('invalid chat history')
        return value

    def session_turns(self, session_key: str) -> tuple[dict[str, Any], ...]:
        return self._session_json_list(session_key, "turns_json")

    def session_memory(self, session_key: str) -> dict[str, Any]:
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT memory_json FROM bot_sessions WHERE session_key = ?",
                (session_key,),
            ).fetchone()
        default = _default_session_memory()
        if row is None:
            return default
        try:
            payload = json.loads(str(row[0] or "{}"))
        except Exception:
            return default
        if not isinstance(payload, dict):
            return default
        version = _memory_integer(payload.get("version"), default=1, minimum=1)
        compacted_turn_count = _memory_integer(
            payload.get("compacted_turn_count"),
            default=0,
            minimum=0,
        )
        if version is None or compacted_turn_count is None:
            return default
        pinned_state = payload.get("pinned_state")
        episodes = payload.get("episodes")
        if pinned_state is not None and not isinstance(pinned_state, dict):
            return default
        if episodes is not None and not isinstance(episodes, list):
            return default
        return {
            "version": version,
            "compacted_turn_count": compacted_turn_count,
            "pinned_state": dict(pinned_state or {}),
            "episodes": [dict(item) for item in episodes or () if isinstance(item, dict)],
        }

    def update_session_memory(
        self,
        session_key: str,
        memory: dict[str, Any],
        *,
        expected_compacted_turn_count: int | None = None,
    ) -> bool:
        encoded_memory = json.dumps(memory, ensure_ascii=False, default=str, allow_nan=False)
        self._ensure_schema()
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if expected_compacted_turn_count is not None:
                row = conn.execute(
                    "SELECT memory_json FROM bot_sessions WHERE session_key = ?",
                    (session_key,),
                ).fetchone()
                current = _json_object(row)
                current_count = _memory_integer(
                    current.get("compacted_turn_count"),
                    default=0,
                    minimum=0,
                )
                expected_count = _memory_integer(
                    expected_compacted_turn_count,
                    default=0,
                    minimum=0,
                )
                if current_count is None or expected_count is None or current_count != expected_count:
                    return False
            conn.execute(
                """
                INSERT INTO bot_sessions (session_key, messages_json, turns_json, memory_json, updated_at)
                VALUES (?, '[]', '[]', ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    memory_json = excluded.memory_json,
                    updated_at = excluded.updated_at
                """,
                (session_key, encoded_memory, now),
            )
        return True

    def _session_json_list(self, session_key: str, column: str) -> tuple[dict[str, Any], ...]:
        if column not in {"messages_json", "turns_json"}:
            raise ValueError("unsupported session column")
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {column} FROM bot_sessions WHERE session_key = ?",
                (session_key,),
            ).fetchone()
        if row is None:
            return ()
        try:
            items = json.loads(str(row[0] or "[]"))
        except Exception:
            return ()
        return tuple(dict(item) for item in items if isinstance(item, dict))

    def acquire_session_run(self, session_key: str, run_id: str, *, ttl_seconds: int, deadline_monotonic: float | None = None) -> bool:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return False
        self._ensure_schema(deadline_monotonic=deadline_monotonic)
        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(seconds=max(1, ttl_seconds))).isoformat()
        with self._connect(deadline_monotonic=deadline_monotonic) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return False
            conn.execute(
                "DELETE FROM bot_session_runs WHERE session_key = ? AND expires_at <= ?",
                (session_key, now.isoformat()),
            )
            try:
                conn.execute(
                    "INSERT INTO bot_session_runs (session_key, run_id, expires_at) VALUES (?, ?, ?)",
                    (session_key, run_id, expires_at),
                )
            except sqlite3.IntegrityError:
                return False
        return True

    def release_session_run(self, session_key: str, run_id: str) -> None:
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM bot_session_runs WHERE session_key = ? AND run_id = ?",
                (session_key, run_id),
            )

    def start_run(
        self,
        run_id: str,
        *,
        contract: ExecutionContract,
        session_key: str | None,
    ) -> None:
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_runs (
                    run_id, request_id, contract_id, session_key, status, cancel_requested,
                    events_json, started_at, finished_at, response_json, contract_json,
                    admission_state, lease_id, deadline_at
                ) VALUES (?, ?, ?, ?, 'running', 0, '[]', ?, NULL, NULL, ?, 'open', ?, ?)
                """,
                (
                    run_id,
                    contract.request_id,
                    contract.contract_id,
                    session_key,
                    utc_now_iso(),
                    json.dumps(contract_to_payload(contract), ensure_ascii=False, default=str),
                    new_id("lease"),
                    (datetime.now(timezone.utc) + timedelta(seconds=max(0, (contract.deadline_monotonic or time.monotonic() + 180) - time.monotonic()))).isoformat(),
                ),
            )

    def append_event(self, event: AppEvent) -> None:
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT events_json, finished_at FROM bot_runs WHERE run_id = ?",
                (event.run_id,),
            ).fetchone()
            if row is None or row[1] is not None:
                return
            try:
                events = json.loads(str(row[0] or "[]"))
            except Exception:
                events = []
            events.append(
                {
                    "event_id": event.event_id,
                    "run_id": event.run_id,
                    "type": event.type,
                    "timestamp": event.timestamp,
                    "payload": event.payload,
                    "visible_ref": event.visible_ref,
                }
            )
            conn.execute(
                "UPDATE bot_runs SET events_json = ? WHERE run_id = ?",
                (json.dumps(events, ensure_ascii=False, default=str), event.run_id),
            )
            state = {
                "model_turn_started": "waiting_model",
                "tool_call": "waiting_tool",
                "tool_result": "running",
            }.get(event.type)
            if state:
                conn.execute("UPDATE bot_runs SET status = ? WHERE run_id = ?", (state, event.run_id))
            termination_reason = _termination_reason(event)
            if termination_reason:
                conn.execute(
                    "UPDATE bot_runs SET termination_reason = ? WHERE run_id = ?",
                    (termination_reason, event.run_id),
                )
            if event.type == "model_turn_completed":
                metrics = _json_object(
                    conn.execute("SELECT metrics_json FROM bot_runs WHERE run_id = ?", (event.run_id,)).fetchone()
                )
                metrics["model_turn_count"] = int(metrics.get("model_turn_count") or 0) + 1
                metrics["model_retry_count"] = max(
                    int(metrics.get("model_retry_count") or 0),
                    int(event.payload.get("model_retry_count") or 0),
                )
                metrics["usage"] = dict(event.payload.get("usage_total") or event.payload.get("usage") or {})
                conn.execute(
                    "UPDATE bot_runs SET metrics_json = ? WHERE run_id = ?",
                    (json.dumps(metrics, ensure_ascii=False, default=str), event.run_id),
                )
            elif event.type == "context_compacted":
                metrics = _json_object(
                    conn.execute("SELECT metrics_json FROM bot_runs WHERE run_id = ?", (event.run_id,)).fetchone()
                )
                metrics["usage"] = dict(event.payload.get("usage_total") or {})
                conn.execute(
                    "UPDATE bot_runs SET metrics_json = ? WHERE run_id = ?",
                    (json.dumps(metrics, ensure_ascii=False, default=str), event.run_id),
                )
            elif event.type == "run_metrics":
                metrics = _json_object(conn.execute("SELECT metrics_json FROM bot_runs WHERE run_id=?", (event.run_id,)).fetchone())
                metrics.update(event.payload)
                conn.execute("UPDATE bot_runs SET metrics_json=? WHERE run_id=?", (json.dumps(metrics, ensure_ascii=False), event.run_id))
            elif event.type == "tool_result":
                metrics = _json_object(
                    conn.execute("SELECT metrics_json FROM bot_runs WHERE run_id = ?", (event.run_id,)).fetchone()
                )
                metrics["tool_call_count"] = int(metrics.get("tool_call_count") or 0) + 1
                conn.execute(
                    "UPDATE bot_runs SET metrics_json = ? WHERE run_id = ?",
                    (json.dumps(metrics, ensure_ascii=False, default=str), event.run_id),
                )

    def finish_run(self, result: AppResult, *,
                   reply: dict[str, Any] | None = None, reply_builder: Any = None,
                   deadline_monotonic: float | None = None, chat_messages: list[dict] | None = None) -> AppResult:
        self._ensure_schema(deadline_monotonic=deadline_monotonic)
        with self._connect(deadline_monotonic=deadline_monotonic) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.row_factory = sqlite3.Row
            raw = conn.execute("SELECT * FROM bot_runs WHERE run_id=?", (result.run_id,)).fetchone()
            if raw is None:
                raise ValueError("run not found")
            row = dict(raw)
            if row['finished_at'] is not None:
                saved = json.loads(row['response_json'] or '{}')
                return replace(result, status=row['status'], ok=saved.get('ok') is True,
                    user_response=str(saved.get('user_response') or ''), error=saved.get('error'))
            if result.status == 'answered' and row['admission_state'] != 'commit':
                raise ValueError("answer has no committed admission")
            if result.status == 'answered' and deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                raise TimeoutError('answer persistence exceeded interaction deadline')
            if row['admission_state'] == 'cancel':
                result = replace(result, status='cancelled', ok=False, user_response='Bot 运行已取消。', error={'code':'CANCELLED'})
            response = {'status':result.status, 'ok':result.ok, 'user_response':result.user_response, 'error':result.error}
            events = json.loads(row['events_json'])
            for event in events:
                if event.get('type') == 'final_result':
                    event['payload'].update(status=result.status, ok=result.ok,
                                            error_code=str((result.error or {}).get('code') or ''))
            conn.execute("""UPDATE bot_runs SET status=?,finished_at=?,response_json=?,progress_json=?,events_json=?,
                admission_state=CASE WHEN admission_state='open' THEN 'discard' ELSE admission_state END
                WHERE run_id=?""", (result.status, utc_now_iso(), json.dumps(response, ensure_ascii=False),
                    '{}', json.dumps(events, ensure_ascii=False), result.run_id))
            if result.status == 'answered':
                if chat_messages is not None and row['session_key']:
                    conn.execute('CREATE TABLE IF NOT EXISTS bot_chat_context (session_key TEXT PRIMARY KEY, messages_json TEXT NOT NULL)')
                    conn.execute('INSERT INTO bot_chat_context VALUES (?,?) ON CONFLICT(session_key) DO UPDATE SET messages_json=excluded.messages_json',
                                 (row['session_key'], json.dumps(chat_messages, ensure_ascii=False, allow_nan=False)))
                if reply_builder is not None:
                    reply = reply_builder(result)
                if reply:
                    self._enqueue_reply(conn, delivery_key=reply['delivery_key'], channel=reply['channel'],
                        payload=reply['payload'], authorization=reply.get('authorization'), session_key=row['session_key'], run_id=result.run_id)
                if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                    raise TimeoutError('answer persistence exceeded interaction deadline')
        return result
    def request_cancel(self, run_id: str, *, connection: sqlite3.Connection | None = None) -> bool:
        if connection is None:
            self._ensure_schema()
            with closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                cancelled = self.request_cancel(run_id, connection=conn)
            if cancelled:
                # Never publish cancellation before commit. Callers supplying
                # their own transaction are observed through the database state.
                _cancel_checks(self.path, run_id).clear()
            return cancelled
        cursor = connection.execute(
            """
            UPDATE bot_runs
            SET cancel_requested = 1, admission_state = 'cancel'
            WHERE run_id = ?
              AND status IN ('running', 'waiting_model', 'waiting_tool')
              AND admission_state = 'open'
            """,
            (run_id,),
        )
        return bool(cursor.rowcount)

    def cancel_session_run(self, session_key: str, *, connection: sqlite3.Connection,
                           trusted_identity: dict[str, str]) -> dict[str, Any]:
        """Use the inbound dedup transaction; never open or initialize another DB."""
        database = next((row[2] for row in connection.execute("PRAGMA database_list") if row[1] == "main"), "")
        if not database or Path(database).resolve() != self.path.resolve() or not connection.in_transaction:
            raise ValueError("analysis cancellation requires the same inbound database transaction")
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_runs'").fetchone() is None:
            return {
                "status": "no_active_run",
                "target_run_id": None,
                "target_run_ids": [],
                "cancelled_run_ids": [],
            }
        if set(trusted_identity) == {
            "authenticated_channel", "authenticated_sender_id", "authenticated_conversation_id",
            "authority_scope", "config_path",
        }:
            # ponytail: scan active runs across generations; index trusted identity if this grows large.
            def matches_identity(row):
                try:
                    source = json.loads(row["contract_json"]).get("input", {})
                    return isinstance(source, dict) and all(
                        str(source.get(key) or "") == value for key, value in trusted_identity.items())
                except (TypeError, ValueError, AttributeError):
                    return False

            active = connection.execute("""SELECT run_id, admission_state, contract_json FROM bot_runs
                WHERE status IN ('running', 'waiting_model', 'waiting_tool')
                ORDER BY started_at DESC, run_id DESC""").fetchall()
            rows = [row for row in active if matches_identity(row)]
        else:
            rows = connection.execute("""SELECT run_id, admission_state, contract_json FROM bot_runs
                WHERE session_key = ? AND status IN ('running', 'waiting_model', 'waiting_tool')
                ORDER BY started_at DESC, run_id DESC""", (session_key,)).fetchall()
            try:
                mismatch = any(
                    any(
                        str(json.loads(row["contract_json"]).get("input", {}).get(key) or "") != value
                        for key, value in trusted_identity.items()
                    )
                    for row in rows
                )
            except (TypeError, ValueError, AttributeError):
                mismatch = True
            if mismatch:
                return {
                    "status": "not_ready",
                    "target_run_id": None,
                    "target_run_ids": [],
                    "cancelled_run_ids": [],
                }
        if not rows:
            return {
                "status": "no_active_run",
                "target_run_id": None,
                "target_run_ids": [],
                "cancelled_run_ids": [],
            }
        outcomes = [(row, self.request_cancel(row["run_id"], connection=connection)) for row in rows]
        target_ids = [str(row["run_id"]) for row in rows]
        cancelled_ids = [
            str(row["run_id"])
            for row, cancelled in outcomes
            if cancelled or row["admission_state"] == "cancel"
        ]
        if cancelled_ids:
            status = "cancelled"
            primary_run_id = cancelled_ids[0]
        elif rows[0]["admission_state"] == "commit":
            status = "completed"
            primary_run_id = str(rows[0]["run_id"])
        else:
            status = "not_ready"
            primary_run_id = str(rows[0]["run_id"])
        return {
            "status": status,
            "target_run_id": primary_run_id,
            "target_run_ids": target_ids,
            "cancelled_run_ids": cancelled_ids,
        }

    def claim_admission_decision(self, run_id: str, desired: str) -> str:
        if desired not in {"commit", "discard"}:
            raise ValueError("admission decision must be commit or discard")
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, admission_state FROM bot_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None or str(row[0] or "") not in {
                "running",
                "waiting_model",
                "waiting_tool",
            }:
                raise RuntimeError("run unavailable for admission")
            state = str(row[1] or "")
            if state == "open":
                conn.execute(
                    "UPDATE bot_runs SET admission_state = ? WHERE run_id = ? AND admission_state = 'open'",
                    (desired, run_id),
                )
                state = desired
            if state not in {"commit", "discard", "cancel"}:
                raise RuntimeError("run admission state is invalid")
            return state

    def is_cancel_requested(self, run_id: str) -> bool:
        state = _readiness_state(self.path)
        checks = _cancel_checks(self.path, run_id)
        cached = checks.get("result")
        if cached is not None and cached[0] == state:
            return cached[1]

        def connect() -> sqlite3.Connection:
            return _connect_bot_probe(self.path, state, self._connect)

        readiness = _bot_readiness(self.path, state, connect=connect)
        if readiness is None or not readiness[1]:
            return False
        with closing(connect()) as conn:
            conn.execute("PRAGMA query_only=ON")
            row = conn.execute(
                "SELECT cancel_requested FROM bot_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        cancelled = bool(row and row[0])
        if state.cacheable and _readiness_state(self.path) == state:
            checks["result"] = (state, cancelled)
        return cancelled

    def run_record(self, run_id: str) -> dict[str, Any] | None:
        self._ensure_schema()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM bot_runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_runs(self, *, limit: int = 20) -> tuple[dict[str, Any], ...]:
        self._ensure_schema()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM bot_runs ORDER BY started_at DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return tuple(dict(row) for row in rows)

    def run_events(self, run_id: str, *, after_event_id: str | None = None) -> tuple[dict[str, Any], ...]:
        record = self.run_record(run_id)
        if record is None:
            return ()
        try:
            events = [dict(item) for item in json.loads(str(record.get("events_json") or "[]")) if isinstance(item, dict)]
        except Exception:
            return ()
        if not after_event_id:
            return tuple(events)
        for index, item in enumerate(events):
            if str(item.get("event_id") or "") == str(after_event_id):
                return tuple(events[index + 1 :])
        return tuple(events)

    def mark_stale_runs_interrupted(self, *, older_than_seconds: int = 600) -> int:
        self._ensure_schema()
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max(1, int(older_than_seconds)))).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                UPDATE bot_runs
                SET status = CASE WHEN admission_state = 'cancel' THEN 'cancelled' ELSE 'interrupted' END,
                    finished_at = ?,
                    termination_reason = CASE WHEN admission_state = 'cancel' THEN 'CANCELLED' ELSE 'host_restart_or_stale_run' END,
                    admission_state = CASE
                        WHEN admission_state = 'open' THEN 'discard'
                        ELSE admission_state
                    END,
                    progress_json = '{}'
                WHERE status IN ('running', 'waiting_model', 'waiting_tool') AND started_at < ?
                """,
                (utc_now_iso(), cutoff),
            )
        return int(cursor.rowcount)

    def enqueue_reply(
        self,
        *,
        delivery_key: str,
        channel: str,
        payload: dict[str, Any],
        session_key: str | None = None,
        run_id: str | None = None,
        authorization: dict[str, Any] | None = None,
        reply_route: str = "deterministic",
        payload_ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._enqueue_reply(
                conn,
                delivery_key=delivery_key,
                channel=channel,
                payload=payload,
                authorization=authorization,
                session_key=session_key,
                run_id=run_id,
                reply_route=reply_route,
                payload_ttl_seconds=payload_ttl_seconds,
            )

    @staticmethod
    def _enqueue_reply(
        conn: sqlite3.Connection,
        *,
        delivery_key: str,
        channel: str,
        payload: dict[str, Any],
        session_key: str | None = None,
        run_id: str | None = None,
        authorization: dict[str, Any] | None = None,
        reply_route: str = "deterministic",
        payload_ttl_seconds: int | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        from src.application.bot.config_scope import freeze_reply_authorization

        normalized_route = str(reply_route or "deterministic").strip() or "deterministic"
        payload_sha256 = canonical_reply_payload_sha256(payload)
        frozen = freeze_reply_authorization(authorization, channel=channel, payload=payload)
        if (
            isinstance(authorization, dict)
            and authorization.get("destination") is not None
            and frozen is not None
            and authorization.get("destination") != frozen.get("destination")
        ):
            raise ReplyPayloadConflictError("REPLY_PAYLOAD_CONFLICT: authorization destination mismatch")
        now = now or utc_now_iso()
        # Always scrub expired/terminal payloads BEFORE checking or returning an existing key.
        _scrub_terminal_replies(conn, now_iso=now)
        payload_expires_at: str | None = None
        if normalized_route == "analysis":
            ttl = UNKNOWN_DELIVERY_TTL_SECONDS
            if payload_ttl_seconds is not None:
                ttl = min(ttl, max(1, int(payload_ttl_seconds)))
            payload_expires_at = compute_unknown_delivery_expiry(now, ttl_seconds=ttl)
        elif payload_ttl_seconds is not None:
            payload_expires_at = (
                datetime.fromisoformat(now.replace("Z", "+00:00"))
                + timedelta(seconds=max(1, int(payload_ttl_seconds)))
            ).isoformat()

        encoded_payload = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        cursor = conn.execute(
            """
            INSERT INTO bot_reply_outbox (
                delivery_key, channel, session_key, run_id, payload_json, payload_sha256,
                payload_expires_at, reply_route, status,
                attempt_count, next_attempt_at, last_error, created_at, updated_at, delivered_at, authorization_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, NULL, ?, ?, NULL, ?)
            ON CONFLICT(delivery_key) DO NOTHING
            """,
            (
                str(delivery_key),
                str(channel),
                session_key,
                run_id,
                encoded_payload,
                payload_sha256,
                payload_expires_at,
                normalized_route,
                now,
                now,
                now,
                json.dumps(frozen, ensure_ascii=False, sort_keys=True) if frozen else None,
            ),
        )
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM bot_reply_outbox WHERE delivery_key = ?",
            (str(delivery_key),),
        ).fetchone()
        if row is None:
            return {}
        existing = dict(row)
        if not cursor.rowcount:
            _assert_reply_idempotent_match(
                existing=existing,
                channel=str(channel),
                reply_route=normalized_route,
                payload_sha256=payload_sha256,
                frozen_authorization=frozen,
            )
            stored_payload = str(existing.get("payload_json") or "").strip()
            if stored_payload != "{}":
                if verify_reply_payload_integrity(existing.get("payload_json"), existing.get("payload_sha256")) is None:
                    raise ReplyPayloadConflictError(
                        "REPLY_PAYLOAD_CONFLICT: stored reply payload integrity verification failed"
                    )
        return {**existing, "enqueued_new": bool(cursor.rowcount)}

    def purge_expired_replies(self, *, now: str | None = None) -> int:
        """Standalone maintenance pass that clears terminal and expired unknown/analysis reply bodies."""
        self._ensure_schema()
        now_text = now or utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return _scrub_terminal_replies(conn, now_iso=now_text)

    def reply_payload(self, delivery_key: str, *, now: str | None = None) -> dict[str, Any]:
        self._ensure_schema()
        now_text = now or utc_now_iso()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            _scrub_terminal_replies(conn, now_iso=now_text)
            row = conn.execute(
                "SELECT payload_json, payload_sha256, status, created_at, payload_expires_at, reply_route FROM bot_reply_outbox WHERE delivery_key=?",
                (delivery_key,),
            ).fetchone()
        if row is None:
            return {}
        expiry = effective_reply_payload_expiry(
            created_at=row["created_at"],
            payload_expires_at=row["payload_expires_at"],
            status=str(row["status"] or ""),
            reply_route=str(row["reply_route"] or "deterministic"),
        )
        if expiry is not None:
            now_dt = datetime.fromisoformat(str(now_text).replace("Z", "+00:00"))
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            if now_dt.astimezone(timezone.utc) >= expiry:
                return {}
        verified = verify_reply_payload_integrity(row["payload_json"], row["payload_sha256"])
        return verified if isinstance(verified, dict) else {}

    def _has_reply_work(self, *, now: str | None = None) -> bool:
        try:
            validate_private_sqlite_target(self.path)
        except FileNotFoundError:
            return False
        with closing(self._connect()) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_reply_outbox'",
            ).fetchone() is None:
                return False
            if conn.execute(
                f"""
                SELECT 1 FROM bot_reply_outbox
                WHERE status IN ('pending', 'retryable_failed', 'delivering')
                   OR ({_REPLY_PAYLOAD_CLEANUP_CONDITION})
                LIMIT 1
                """,
            ).fetchone() is not None:
                return True
            return _has_expired_reply_payloads(conn, now_iso=now)

    def has_reply_recovery_work(self, *, now: str | None = None) -> bool:
        """Check for recovery or cleanup without claiming a reply."""
        if self._has_reply_work(now=now):
            return True
        assert_bot_ready(self.path, connect=self._connect)
        return False

    def claim_reply(
        self,
        *,
        delivery_key: str | None = None,
        channel: str | None = None,
        before: str | None = None,
        authorize: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any] | None:
        # Polls skip the write path when there is no recovery or legacy/expired payload cleanup.
        # Check all channels because lease and expiry maintenance below is shared.
        if not delivery_key and not self.has_reply_recovery_work(now=before):
            return None
        self._ensure_schema()
        now = before or utc_now_iso()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            _scrub_terminal_replies(conn, now_iso=now)
            conn.execute(
                """UPDATE bot_reply_outbox SET last_error = 'delivery_outcome_unknown',
                   status = CASE WHEN status = 'delivering' THEN status ELSE 'delivery_unknown' END
                   WHERE channel = 'feishu' AND attempt_count > 0 AND replay_until IS NULL
                     AND status IN ('pending', 'retryable_failed', 'delivering')"""
            )
            now_dt = datetime.fromisoformat(str(now).replace("Z", "+00:00"))
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            capability_cutoff = (
                now_dt - timedelta(seconds=REPLY_CAPABILITY_TTL_SECONDS)
            ).isoformat()
            delivery_cutoff = (
                now_dt - timedelta(seconds=REPLY_DELIVERY_LEASE_SECONDS)
            ).isoformat()
            # Analysis replies freeze immediately on lease loss across ALL channels (never auto-retry).
            conn.execute(
                """
                UPDATE bot_reply_outbox
                SET status = 'delivery_unknown',
                    last_error = 'delivery_outcome_unknown',
                    updated_at = ?
                WHERE status = 'delivering'
                  AND reply_route = 'analysis'
                  AND updated_at <= ?
                """,
                (now, delivery_cutoff),
            )
            conn.execute(
                """
                UPDATE bot_reply_outbox
                SET status = 'retryable_failed', next_attempt_at = ?,
                    last_error = CASE WHEN channel = 'feishu' THEN 'delivery_outcome_unknown'
                                      ELSE 'delivery lease expired' END, updated_at = ?
                WHERE status = 'delivering' AND reply_route != 'analysis' AND updated_at <= ?
                """,
                (now, now, delivery_cutoff),
            )
            conn.execute(
                """
                UPDATE bot_reply_outbox SET status = 'delivery_unknown', updated_at = ?
                WHERE channel = 'feishu' AND status IN ('pending', 'retryable_failed')
                  AND last_error = 'delivery_outcome_unknown'
                  AND (julianday(replay_until) IS NULL OR julianday(replay_until) <= julianday(?))
                """,
                (now, now),
            )
            # Ensure newly-frozen unknown rows also get backfilled expiry anchored at created_at, then scrub expired.
            _scrub_terminal_replies(conn, now_iso=now)
            # Recovered leases must pass the same capability TTL as pending replies.
            conn.execute(
                """
                UPDATE bot_reply_outbox
                SET status = CASE WHEN (channel = 'feishu' OR reply_route = 'analysis') AND last_error = 'delivery_outcome_unknown'
                                  THEN 'delivery_unknown' ELSE 'expired' END,
                    payload_json = CASE WHEN (channel = 'feishu' OR reply_route = 'analysis') AND last_error = 'delivery_outcome_unknown'
                                        THEN payload_json ELSE '{}' END,
                    last_error = CASE WHEN (channel = 'feishu' OR reply_route = 'analysis') AND last_error = 'delivery_outcome_unknown'
                                      THEN last_error ELSE NULL END, updated_at = ?
                WHERE status IN ('pending', 'retryable_failed') AND created_at <= ?
                """,
                (now, capability_cutoff),
            )
            _scrub_terminal_replies(conn, now_iso=now)
            if delivery_key:
                candidates = conn.execute(
                    """
                    SELECT * FROM bot_reply_outbox
                    WHERE delivery_key = ?
                      AND status IN ('pending', 'retryable_failed')
                      AND payload_json != '{}'
                      AND next_attempt_at <= ?
                    """,
                    (str(delivery_key), now),
                ).fetchall()
            elif channel:
                candidates = conn.execute(
                    """
                    SELECT * FROM bot_reply_outbox
                    WHERE channel = ?
                      AND status IN ('pending', 'retryable_failed')
                      AND payload_json != '{}'
                      AND next_attempt_at <= ?
                    ORDER BY next_attempt_at, created_at, delivery_key
                    """,
                    (str(channel), now),
                ).fetchall()
            else:
                candidates = conn.execute(
                    """
                    SELECT * FROM bot_reply_outbox
                    WHERE status IN ('pending', 'retryable_failed')
                      AND payload_json != '{}'
                      AND next_attempt_at <= ?
                    ORDER BY next_attempt_at, created_at, delivery_key
                    """,
                    (now,),
                ).fetchall()
            row = None
            for candidate in candidates:
                if verify_reply_payload_integrity(candidate["payload_json"], candidate["payload_sha256"]) is None:
                    # Quarantine unrecoverable/corrupt/NaN/digest-missing row without forging a digest
                    # and without blocking the next healthy row in queue order.
                    conn.execute(
                        """
                        UPDATE bot_reply_outbox
                        SET status = 'terminal_failed',
                            payload_json = '{}',
                            receipt_json = '{}',
                            last_error = 'reply_payload_integrity_failed',
                            updated_at = ?
                        WHERE delivery_key = ?
                        """,
                        (now, candidate["delivery_key"]),
                    )
                    if delivery_key:
                        return None
                    continue
                if _is_retired_model_outbox_row(conn, candidate):
                    conn.execute(
                        """
                        UPDATE bot_reply_outbox
                        SET status = 'terminal_failed',
                            payload_json = '{}',
                            receipt_json = '{}',
                            last_error = 'retired_model_preview_blocked',
                            updated_at = ?
                        WHERE delivery_key = ?
                        """,
                        (now, candidate["delivery_key"]),
                    )
                    if delivery_key:
                        return None
                    continue
                row = candidate
                break
            if row is None:
                return None
            if authorize is not None:
                auth_outcome = authorize(dict(row))
                if auth_outcome is not True:
                    is_analysis = str(row["reply_route"] or "deterministic") == "analysis"
                    if is_analysis and auth_outcome is False:
                        minimal_auth = _minimal_expiry_authorization_json(row["authorization_json"])
                        conn.execute(
                            """
                            UPDATE bot_reply_outbox
                            SET status = 'terminal_failed',
                                payload_json = '{}',
                                receipt_json = '{}',
                                authorization_json = ?,
                                last_error = 'authorization_revoked',
                                updated_at = ?
                            WHERE delivery_key = ?
                            """,
                            (minimal_auth, now, row["delivery_key"]),
                        )
                        return {
                            "authorization_blocked": True,
                            "authorization_revoked": True,
                            "delivery_key": row["delivery_key"],
                        }
                    next_attempt = (now_dt + timedelta(seconds=30)).isoformat()
                    conn.execute("UPDATE bot_reply_outbox SET next_attempt_at=? WHERE delivery_key=?",
                                 (next_attempt, row["delivery_key"]))
                    return {"authorization_blocked": True, "delivery_key": row["delivery_key"]}
            conn.execute(
                """
                UPDATE bot_reply_outbox
                SET status = 'delivering', attempt_count = attempt_count + 1, updated_at = ?,
                    replay_until = CASE WHEN channel = 'feishu' AND
                                             last_error IS NOT 'delivery_outcome_unknown'
                                        THEN ? ELSE replay_until END
                WHERE delivery_key = ?
                """,
                (now, (now_dt + timedelta(seconds=FEISHU_REPLY_REPLAY_SECONDS)).isoformat(), row["delivery_key"]),
            )
            return dict(conn.execute("SELECT * FROM bot_reply_outbox WHERE delivery_key = ?",
                                     (row["delivery_key"],)).fetchone())

    def verify_reply_claim_ready(
        self,
        delivery_key: str,
        *,
        attempt_count: int | None = None,
        now: str | None = None,
    ) -> tuple[bool, str | None]:
        """Re-check live outbox row state, claim lease, payload integrity, and expiry before transport send."""
        self._ensure_schema()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT status, attempt_count, channel, reply_route, created_at,
                       payload_expires_at, replay_until, payload_json, payload_sha256
                FROM bot_reply_outbox
                WHERE delivery_key = ?
                """,
                (str(delivery_key),),
            ).fetchone()
        if row is None:
            return False, "reply_claim_missing"
        status = str(row["status"] or "")
        if status != "delivering":
            return False, "reply_claim_superseded"
        if attempt_count is not None and int(row["attempt_count"] or 0) != int(attempt_count):
            return False, "reply_claim_superseded"
        if verify_reply_payload_integrity(row["payload_json"], row["payload_sha256"]) is None:
            return False, "reply_payload_scrubbed"
        # Sample fresh clock AFTER SQLite lock acquisition & query completion
        # so lock waits cannot carry a stale pre-lock timestamp past expiry.
        fresh_now_dt = datetime.now(timezone.utc)
        if now is not None:
            supplied_dt = datetime.fromisoformat(str(now).replace("Z", "+00:00"))
            if supplied_dt.tzinfo is None:
                supplied_dt = supplied_dt.replace(tzinfo=timezone.utc)
            now_dt = max(supplied_dt, fresh_now_dt)
        else:
            now_dt = fresh_now_dt
        expiry_dt = effective_reply_payload_expiry(
            created_at=row["created_at"],
            payload_expires_at=row["payload_expires_at"],
            status=status,
            reply_route=str(row["reply_route"] or "deterministic"),
        )
        if expiry_dt is not None and now_dt >= expiry_dt:
            return False, "reply_payload_expired"
        if str(row["channel"] or "") == "feishu" and row["replay_until"]:
            try:
                replay_dt = datetime.fromisoformat(str(row["replay_until"]).replace("Z", "+00:00"))
                if replay_dt.tzinfo is None:
                    replay_dt = replay_dt.replace(tzinfo=timezone.utc)
                if now_dt >= replay_dt:
                    return False, "reply_replay_window_expired"
            except ValueError:
                return False, "reply_replay_window_expired"
        return True, None

    def mark_reply_delivered(
        self, delivery_key: str, *, attempt_count: int | None = None, receipt: dict[str, Any] | None = None,
    ) -> bool:
        """Fence supplied generations and persist their receipt with successful settlement."""
        from src.application.bot.control.audit import InboundAuditStore

        self._ensure_schema()
        now = utc_now_iso()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                """
                UPDATE bot_reply_outbox
                SET status = 'delivered', payload_json = '{}', delivered_at = ?, updated_at = ?, last_error = NULL,
                    receipt_json = ?
                WHERE delivery_key = ? AND status = 'delivering'
                  AND ((? IS NULL AND channel != 'feishu') OR attempt_count = ?)
                """,
                (now, now, json.dumps(receipt or {}, ensure_ascii=False), str(delivery_key), attempt_count, attempt_count),
            )
            if not cursor.rowcount:
                return False
            row = conn.execute("SELECT channel FROM bot_reply_outbox WHERE delivery_key = ?", (delivery_key,)).fetchone()
            if receipt and row["channel"] == "feishu" and delivery_key.startswith("feishu:"):
                audit_exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'inbound_command_audit'",
                ).fetchone()
                if audit_exists:
                    InboundAuditStore.merge_response_data_in_transaction(
                        conn, command_id=delivery_key.removeprefix("feishu:"), data={"reply": receipt},
                    )
        return True

    def select_reply_fallback(self, delivery_key: str, *, attempt_count: int) -> bool:
        self._ensure_schema()
        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE bot_reply_outbox
                   SET payload_json = json_set(payload_json, '$.fallback_selected', json('true'))
                   WHERE delivery_key = ? AND channel = 'feishu' AND status = 'delivering'
                     AND reply_route != 'analysis'
                     AND attempt_count = ? AND last_error IS NOT 'delivery_outcome_unknown'""",
                (delivery_key, attempt_count),
            )
        return bool(cursor.rowcount)

    def mark_reply_failed(
        self,
        delivery_key: str,
        *,
        error: str,
        retryable: bool,
        retry_after_seconds: int = 30,
        attempt_count: int | None = None,
        delivery_unknown: bool = False,
    ) -> bool:
        self._ensure_schema()
        now = datetime.now(timezone.utc)
        next_attempt = now + timedelta(seconds=max(0, int(retry_after_seconds)))
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT channel, reply_route, created_at, payload_expires_at, last_error, replay_until, authorization_json FROM bot_reply_outbox WHERE delivery_key = ? AND status = 'delivering'",
                (str(delivery_key),),
            ).fetchone()
            if existing is None:
                return False
            is_analysis = str(existing["reply_route"] or "deterministic") == "analysis"
            is_unknown = bool(delivery_unknown) or str(existing["last_error"] or "") == REPLY_OUTCOME_UNKNOWN
            unknown_expiry = existing["payload_expires_at"]
            if is_unknown and unknown_expiry is None:
                unknown_expiry = compute_unknown_delivery_expiry(existing["created_at"])

            if error == "authorization_revoked" and not retryable:
                minimal_auth = _minimal_expiry_authorization_json(existing["authorization_json"])
                cursor = conn.execute(
                    """
                    UPDATE bot_reply_outbox
                    SET status = 'terminal_failed',
                        payload_json = '{}',
                        receipt_json = '{}',
                        authorization_json = ?,
                        last_error = 'authorization_revoked',
                        updated_at = ?
                    WHERE delivery_key = ? AND status = 'delivering'
                      AND ((? IS NULL AND channel != 'feishu') OR attempt_count = ?)
                    """,
                    (
                        minimal_auth,
                        now.isoformat(),
                        str(delivery_key),
                        attempt_count,
                        attempt_count,
                    ),
                )
            elif is_analysis and is_unknown:
                # Analysis unknown outcome freezes immediately across all channels; TTL stays anchored at created_at.
                expiry_dt = effective_reply_payload_expiry(
                    created_at=existing["created_at"],
                    payload_expires_at=unknown_expiry,
                    status="delivery_unknown",
                    reply_route="analysis",
                )
                if expiry_dt is None or now >= expiry_dt:
                    minimal_auth = _minimal_expiry_authorization_json(existing["authorization_json"])
                    cursor = conn.execute(
                        """
                        UPDATE bot_reply_outbox
                        SET status = 'delivery_unknown',
                            payload_json = '{}',
                            receipt_json = '{}',
                            authorization_json = ?,
                            next_attempt_at = ?,
                            last_error = 'delivery_outcome_unknown',
                            payload_expires_at = COALESCE(payload_expires_at, ?),
                            updated_at = ?
                        WHERE delivery_key = ? AND status = 'delivering'
                          AND ((? IS NULL AND channel != 'feishu') OR attempt_count = ?)
                        """,
                        (
                            minimal_auth,
                            next_attempt.isoformat(),
                            unknown_expiry,
                            now.isoformat(),
                            str(delivery_key),
                            attempt_count,
                            attempt_count,
                        ),
                    )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE bot_reply_outbox
                        SET status = 'delivery_unknown',
                            next_attempt_at = ?,
                            last_error = 'delivery_outcome_unknown',
                            payload_expires_at = COALESCE(payload_expires_at, ?),
                            updated_at = ?
                        WHERE delivery_key = ? AND status = 'delivering'
                          AND ((? IS NULL AND channel != 'feishu') OR attempt_count = ?)
                        """,
                        (
                            next_attempt.isoformat(),
                            unknown_expiry,
                            now.isoformat(),
                            str(delivery_key),
                            attempt_count,
                            attempt_count,
                        ),
                    )
            elif is_analysis and not is_unknown and not retryable:
                # Analysis explicit failure scrubs payload, receipt, and non-essential authorization immediately.
                minimal_auth = _minimal_expiry_authorization_json(existing["authorization_json"])
                fixed_error = (
                    error
                    if error in {
                        "authorization_revoked",
                        "reply_payload_integrity_failed",
                        "retired_model_preview_blocked",
                    }
                    else "terminal_delivery_error"
                )
                cursor = conn.execute(
                    """
                    UPDATE bot_reply_outbox
                    SET status = 'terminal_failed',
                        payload_json = '{}',
                        receipt_json = '{}',
                        authorization_json = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE delivery_key = ? AND status = 'delivering'
                      AND ((? IS NULL AND channel != 'feishu') OR attempt_count = ?)
                    """,
                    (
                        minimal_auth,
                        fixed_error,
                        now.isoformat(),
                        str(delivery_key),
                        attempt_count,
                        attempt_count,
                    ),
                )
            else:
                cursor = conn.execute(
                    """
                    UPDATE bot_reply_outbox
                    SET status = CASE
                          WHEN channel = 'feishu' AND (? OR last_error = 'delivery_outcome_unknown')
                          THEN CASE WHEN NOT ? OR julianday(replay_until) IS NULL
                                              OR julianday(replay_until) <= julianday(?)
                                    THEN 'delivery_unknown' ELSE 'retryable_failed' END
                          ELSE ? END,
                        next_attempt_at = ?,
                        payload_json = CASE WHEN ? OR (channel = 'feishu' AND
                                          (? OR last_error = 'delivery_outcome_unknown'))
                                            THEN payload_json ELSE '{}' END,
                        payload_expires_at = CASE
                          WHEN (channel = 'feishu' AND (? OR last_error = 'delivery_outcome_unknown'))
                          THEN COALESCE(payload_expires_at, ?)
                          ELSE payload_expires_at END,
                        last_error = CASE WHEN channel = 'feishu' AND
                                              (? OR last_error = 'delivery_outcome_unknown')
                                          THEN 'delivery_outcome_unknown' ELSE ? END,
                        updated_at = ?
                    WHERE delivery_key = ? AND status = 'delivering'
                      AND ((? IS NULL AND channel != 'feishu') OR attempt_count = ?)
                    """,
                    (
                        delivery_unknown, retryable, now.isoformat(),
                        "retryable_failed" if retryable else "terminal_failed",
                        next_attempt.isoformat(),
                        1 if retryable else 0,
                        delivery_unknown,
                        delivery_unknown,
                        unknown_expiry,
                        delivery_unknown,
                        (
                            error
                            if error in {
                                "authorization_revoked",
                                "reply_payload_integrity_failed",
                                "retired_model_preview_blocked",
                                "reply_claim_check_unavailable",
                            }
                            else ("retryable_delivery_error" if retryable else "terminal_delivery_error")
                        ),
                        now.isoformat(),
                        str(delivery_key),
                        attempt_count,
                        attempt_count,
                    ),
                )
            _scrub_terminal_replies(conn, now_iso=now.isoformat())
        return bool(cursor.rowcount)

    def list_replies(self, *, limit: int = 50, now: str | None = None) -> tuple[dict[str, Any], ...]:
        self._ensure_schema()
        now_text = now or utc_now_iso()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            _scrub_terminal_replies(conn, now_iso=now_text)
            rows = conn.execute(
                "SELECT * FROM bot_reply_outbox ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw_payload = str(item.get("payload_json") or "").strip()
            if raw_payload != "{}" and verify_reply_payload_integrity(item.get("payload_json"), item.get("payload_sha256")) is None:
                item["payload_json"] = "{}"
                item["payload_integrity_failed"] = True
            out.append(item)
        return tuple(out)

    def acquire_lane(self, lane: str, lease_id: str, *, limit: int, ttl_seconds: int, deadline_monotonic: float | None = None) -> bool:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return False
        self._ensure_schema(deadline_monotonic=deadline_monotonic)
        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(seconds=max(1, int(ttl_seconds)))).isoformat()
        with self._connect(deadline_monotonic=deadline_monotonic) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return False
            conn.execute("DELETE FROM bot_lane_leases WHERE expires_at <= ?", (now.isoformat(),))
            active = conn.execute(
                "SELECT COUNT(*) FROM bot_lane_leases WHERE lane = ?",
                (str(lane),),
            ).fetchone()
            if int(active[0] if active else 0) >= max(1, int(limit)):
                return False
            conn.execute(
                "INSERT INTO bot_lane_leases (lane, lease_id, expires_at) VALUES (?, ?, ?)",
                (str(lane), str(lease_id), expires_at),
            )
        return True

    def release_lane(self, lane: str, lease_id: str) -> None:
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM bot_lane_leases WHERE lane = ? AND lease_id = ?",
                (str(lane), str(lease_id)),
            )

    def _connect(self, *, deadline_monotonic: float | None = None) -> sqlite3.Connection:
        # Allow short competing commits without resetting the interaction deadline.
        timeout = 1.0 if deadline_monotonic is None else max(0, min(1.0, deadline_monotonic - time.monotonic()))
        conn = connect_private_sqlite(self.path, timeout=timeout)
        try:
            conn.execute("PRAGMA secure_delete = ON")
        except BaseException:
            conn.close()
            raise
        return conn

    def _ensure_schema(self, *, deadline_monotonic: float | None = None) -> None:
        state = _readiness_state(self.path)
        timeout = 1.0 if deadline_monotonic is None else max(0, min(1.0, deadline_monotonic - time.monotonic()))

        def connect() -> sqlite3.Connection:
            return self._connect(deadline_monotonic=deadline_monotonic)

        readiness = _bot_readiness(
            self.path, state, connect=lambda: _connect_bot_probe(self.path, state, connect, timeout=timeout),
        )
        if (state.database is not None and readiness is not None
                and _schema_versions.get(self.path) == (*state.database[:2], readiness[0])):
            return
        with closing(connect()) as conn, conn:
            identity = validate_private_sqlite_target(self.path)
            ensure_host_schema(conn)
            schema_version = conn.execute("PRAGMA schema_version").fetchone()[0]
        _schema_versions[self.path] = (identity.st_dev, identity.st_ino, schema_version)


def _termination_reason(event: AppEvent) -> str | None:
    if event.type == "run_metrics":
        return str(event.payload.get("termination_reason") or "") or None
    if event.type == "agent_terminated":
        return str(event.payload.get("reason") or "completed")
    if event.type == "run_cancelled":
        return "cancelled"
    if event.type == "budget_exhausted":
        return "budget_exhausted"
    if event.type == "model_error":
        return str(event.payload.get("error_category") or "model_error")
    return None


def _json_object(row: tuple[Any, ...] | sqlite3.Row | None) -> dict[str, Any]:
    raw = row[0] if row else "{}"
    try:
        value = json.loads(str(raw or "{}"))
    except Exception:
        return {}
    return dict(value) if isinstance(value, dict) else {}


def _default_session_memory() -> dict[str, Any]:
    return {"version": 1, "compacted_turn_count": 0, "pinned_state": {}, "episodes": []}


def _memory_integer(value: Any, *, default: int, minimum: int) -> int | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not isfinite(value) or not value.is_integer():
            return None
    try:
        normalized = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return normalized if normalized >= minimum else default


def _assert_reply_idempotent_match(
    *,
    existing: dict[str, Any],
    channel: str,
    reply_route: str,
    payload_sha256: str,
    frozen_authorization: dict[str, Any] | None,
) -> None:
    existing_digest = existing.get("payload_sha256")
    if not is_valid_payload_sha256(existing_digest):
        raise ReplyPayloadConflictError("REPLY_PAYLOAD_CONFLICT: existing reply payload digest is unknown")
    if existing_digest != payload_sha256:
        raise ReplyPayloadConflictError("REPLY_PAYLOAD_CONFLICT: payload digest mismatch")
    if str(existing.get("channel") or "") != channel:
        raise ReplyPayloadConflictError("REPLY_PAYLOAD_CONFLICT: channel mismatch")
    existing_route = str(existing.get("reply_route") or "deterministic")
    if existing_route != reply_route:
        raise ReplyPayloadConflictError("REPLY_PAYLOAD_CONFLICT: reply route mismatch")

    raw_existing_auth = existing.get("authorization_json")
    existing_auth: dict[str, Any] | None = None
    if raw_existing_auth:
        try:
            loaded = json.loads(str(raw_existing_auth))
            if not isinstance(loaded, dict):
                raise ReplyPayloadConflictError("REPLY_PAYLOAD_CONFLICT: invalid stored authorization")
            existing_auth = loaded
        except ReplyPayloadConflictError:
            raise
        except Exception as exc:
            raise ReplyPayloadConflictError("REPLY_PAYLOAD_CONFLICT: corrupt stored authorization") from exc

    if (existing_auth is None) != (frozen_authorization is None):
        raise ReplyPayloadConflictError("REPLY_PAYLOAD_CONFLICT: authorization presence mismatch")
    if existing_auth is not None and frozen_authorization is not None:
        for key in _AUTH_CONFLICT_KEYS:
            if key in existing_auth or key in frozen_authorization:
                if existing_auth.get(key) != frozen_authorization.get(key):
                    raise ReplyPayloadConflictError(f"REPLY_PAYLOAD_CONFLICT: authorization {key} mismatch")


def _is_retired_model_outbox_row(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    delivery_key = str(row["delivery_key"] or "")
    command_id = ""
    for prefix in ("feishu:", "wechat:"):
        if delivery_key.startswith(prefix):
            command_id = delivery_key[len(prefix):]
            break
    if command_id:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbound_command_audit'",
        ).fetchone() is not None:
            audit_row = conn.execute(
                "SELECT intent_name, tool_name, control_json, response_json FROM inbound_command_audit WHERE command_id = ? LIMIT 1",
                (command_id,),
            ).fetchone()
            if audit_row is not None:
                if str(audit_row["intent_name"] or "").strip().startswith("model_"):
                    return True
                if str(audit_row["tool_name"] or "").strip() == "inbound.model":
                    return True
                try:
                    ctrl = json.loads(str(audit_row["control_json"] or "{}"))
                    if isinstance(ctrl, dict) and str(ctrl.get("intent_name") or "").strip().startswith("model_"):
                        return True
                except Exception:
                    pass
                try:
                    resp = json.loads(str(audit_row["response_json"] or "{}"))
                    data = resp.get("data") if isinstance(resp, dict) else None
                    if isinstance(data, dict) and str(data.get("operation_type") or "").strip().startswith("model_"):
                        return True
                except Exception:
                    pass
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbound_pending_operations'",
        ).fetchone() is not None:
            op_row = conn.execute(
                "SELECT operation_type FROM inbound_pending_operations WHERE command_id = ? LIMIT 1",
                (command_id,),
            ).fetchone()
            if op_row is not None and str(op_row["operation_type"] or "").strip().startswith("model_"):
                return True
    payload_text = str(row["payload_json"] or "").lower()
    if "/confirm model" in payload_text or "/cancel model" in payload_text:
        return True
    return False


def purge_existing_expired_replies(db_path: Path | None, *, now: str | None = None) -> int:
    """Purge expired/terminal outbox payloads ONLY if the SQLite database file already exists."""
    if db_path is None:
        return 0
    resolved = private_path(db_path)
    if not resolved.is_file():
        return 0
    try:
        store = BotHostStore(resolved)
        if not store._has_reply_work(now=now):
            return 0
        return store.purge_expired_replies(now=now)
    except Exception:
        return 0


__all__ = [
    "BotHostStore",
    "REPLY_OUTCOME_UNKNOWN",
    "ReplyPayloadConflictError",
    "purge_existing_expired_replies",
]
