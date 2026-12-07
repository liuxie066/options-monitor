from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from math import isfinite
from pathlib import Path
from typing import Any, Callable

from src.application.bot.contracts import (
    AppEvent,
    AppResult,
    ExecutionContract,
    contract_to_payload,
    new_id,
    utc_now_iso,
)
from src.application.bot.migration import (
    _ReadinessState,
    _bot_readiness,
    _connect_bot_probe,
    _readiness_state,
    assert_bot_ready,
)
from src.infrastructure.private_storage import (
    connect_private_sqlite,
    private_path,
    validate_private_sqlite_target,
)


REPLY_DELIVERY_LEASE_SECONDS = 300
REPLY_CAPABILITY_TTL_SECONDS = 24 * 60 * 60
FEISHU_REPLY_REPLAY_SECONDS = 60 * 60
REPLY_OUTCOME_UNKNOWN = "delivery_outcome_unknown"
_REPLY_PAYLOAD_CLEANUP_CONDITION = "status IN ('delivered', 'terminal_failed', 'expired') AND payload_json != '{}'"
_schema_versions: dict[Path, tuple[int, int, int]] = {}


@lru_cache(maxsize=256)
def _cancel_checks(path: Path, run_id: str) -> dict[str, tuple[_ReadinessState, bool]]:
    return {}


def _scrub_terminal_replies(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"""
        UPDATE bot_reply_outbox
        SET payload_json = '{{}}', last_error = NULL
        WHERE {_REPLY_PAYLOAD_CLEANUP_CONDITION}
        """
    )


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
            return {"status": "not_ready", "target_run_id": None}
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
            if any(any(str(json.loads(row["contract_json"]).get("input", {}).get(key) or "") != value
                       for key, value in trusted_identity.items()) for row in rows):
                return {"status": "not_ready", "target_run_id": None}
        if not rows:
            return {"status": "no_active_run", "target_run_id": None}
        outcomes = [(row, self.request_cancel(row["run_id"], connection=connection)) for row in rows]
        winner = next(((row, "cancelled") for row, cancelled in outcomes
                       if cancelled or row["admission_state"] == "cancel"), None)
        if winner is None:
            winner = (rows[0], "completed" if rows[0]["admission_state"] == "commit" else "not_ready")
        return {"status": winner[1], "target_run_id": winner[0]["run_id"]}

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
    ) -> dict[str, Any]:
        self._ensure_schema()
        with self._connect() as conn:
            return self._enqueue_reply(conn, delivery_key=delivery_key, channel=channel, payload=payload, authorization=authorization, session_key=session_key, run_id=run_id)

    @staticmethod
    def _enqueue_reply(conn: sqlite3.Connection, *, delivery_key: str, channel: str, payload: dict[str, Any], session_key: str | None = None, run_id: str | None = None, authorization: dict[str, Any] | None = None) -> dict[str, Any]:
        from src.application.bot.config_scope import freeze_reply_authorization

        frozen = freeze_reply_authorization(authorization, channel=channel, payload=payload)
        now = utc_now_iso()
        cursor = conn.execute(
            """
            INSERT INTO bot_reply_outbox (
                delivery_key, channel, session_key, run_id, payload_json, status,
                attempt_count, next_attempt_at, last_error, created_at, updated_at, delivered_at, authorization_json
            ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, NULL, ?, ?, NULL, ?)
            ON CONFLICT(delivery_key) DO NOTHING
            """,
            (
                str(delivery_key),
                str(channel),
                session_key,
                run_id,
                json.dumps(payload, ensure_ascii=False, default=str),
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
        return {**dict(row), "enqueued_new": bool(cursor.rowcount)} if row is not None else {}

    def reply_payload(self, delivery_key: str) -> dict[str, Any]:
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute("SELECT payload_json FROM bot_reply_outbox WHERE delivery_key=?", (delivery_key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def _has_reply_work(self) -> bool:
        try:
            validate_private_sqlite_target(self.path)
        except FileNotFoundError:
            return False
        with closing(self._connect()) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_reply_outbox'",
            ).fetchone() is None:
                return False
            return conn.execute(
                f"""
                SELECT 1 FROM bot_reply_outbox
                WHERE status IN ('pending', 'retryable_failed', 'delivering')
                   OR ({_REPLY_PAYLOAD_CLEANUP_CONDITION})
                LIMIT 1
                """,
            ).fetchone() is not None

    def has_reply_recovery_work(self) -> bool:
        """Check for recovery or cleanup without claiming a reply."""
        if self._has_reply_work():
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
        # Polls skip the write path when there is no recovery or legacy payload cleanup.
        # Check all channels because lease and expiry maintenance below is shared.
        if not delivery_key and not self.has_reply_recovery_work():
            return None
        self._ensure_schema()
        now = before or utc_now_iso()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            _scrub_terminal_replies(conn)
            conn.execute(
                """UPDATE bot_reply_outbox SET last_error = 'delivery_outcome_unknown',
                   status = CASE WHEN status = 'delivering' THEN status ELSE 'delivery_unknown' END
                   WHERE channel = 'feishu' AND attempt_count > 0 AND replay_until IS NULL
                     AND status IN ('pending', 'retryable_failed', 'delivering')"""
            )
            capability_cutoff = (
                datetime.now(timezone.utc) - timedelta(seconds=REPLY_CAPABILITY_TTL_SECONDS)
            ).isoformat()
            delivery_cutoff = (
                datetime.fromisoformat(str(now).replace("Z", "+00:00"))
                - timedelta(seconds=REPLY_DELIVERY_LEASE_SECONDS)
            ).isoformat()
            conn.execute(
                """
                UPDATE bot_reply_outbox
                SET status = 'retryable_failed', next_attempt_at = ?,
                    last_error = CASE WHEN channel = 'feishu' THEN 'delivery_outcome_unknown'
                                      ELSE 'delivery lease expired' END, updated_at = ?
                WHERE status = 'delivering' AND updated_at <= ?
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
            # Recovered leases must pass the same capability TTL as pending replies.
            conn.execute(
                """
                UPDATE bot_reply_outbox
                SET status = CASE WHEN channel = 'feishu' AND last_error = 'delivery_outcome_unknown'
                                  THEN 'delivery_unknown' ELSE 'expired' END,
                    payload_json = CASE WHEN channel = 'feishu' AND last_error = 'delivery_outcome_unknown'
                                        THEN payload_json ELSE '{}' END,
                    last_error = CASE WHEN channel = 'feishu' AND last_error = 'delivery_outcome_unknown'
                                      THEN last_error ELSE NULL END, updated_at = ?
                WHERE status IN ('pending', 'retryable_failed') AND created_at <= ?
                """,
                (utc_now_iso(), capability_cutoff),
            )
            if delivery_key:
                row = conn.execute(
                    """
                    SELECT * FROM bot_reply_outbox
                    WHERE delivery_key = ?
                      AND status IN ('pending', 'retryable_failed')
                      AND next_attempt_at <= ?
                    """,
                    (str(delivery_key), now),
                ).fetchone()
            elif channel:
                row = conn.execute(
                    """
                    SELECT * FROM bot_reply_outbox
                    WHERE channel = ?
                      AND status IN ('pending', 'retryable_failed')
                      AND next_attempt_at <= ?
                    ORDER BY next_attempt_at, created_at, delivery_key LIMIT 1
                    """,
                    (str(channel), now),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM bot_reply_outbox
                    WHERE status IN ('pending', 'retryable_failed') AND next_attempt_at <= ?
                    ORDER BY next_attempt_at, created_at, delivery_key LIMIT 1
                    """,
                    (now,),
                ).fetchone()
            if row is None:
                return None
            if authorize is not None and not authorize(dict(row)):
                next_attempt = (datetime.fromisoformat(str(now).replace("Z", "+00:00"))
                                + timedelta(seconds=30)).isoformat()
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
                (utc_now_iso(), (datetime.fromisoformat(str(now).replace("Z", "+00:00"))
                                + timedelta(seconds=FEISHU_REPLY_REPLAY_SECONDS)).isoformat(), row["delivery_key"]),
            )
            return dict(conn.execute("SELECT * FROM bot_reply_outbox WHERE delivery_key = ?",
                                     (row["delivery_key"],)).fetchone())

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
        next_attempt = now + timedelta(seconds=max(1, int(retry_after_seconds)))
        with self._connect() as conn:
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
                    delivery_unknown, delivery_unknown,
                    "retryable_delivery_error" if retryable else "terminal_delivery_error",
                    now.isoformat(),
                    str(delivery_key),
                    attempt_count,
                    attempt_count,
                ),
            )
        return bool(cursor.rowcount)

    def list_replies(self, *, limit: int = 50) -> tuple[dict[str, Any], ...]:
        self._ensure_schema()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM bot_reply_outbox ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return tuple(dict(row) for row in rows)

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
        return connect_private_sqlite(self.path, timeout=timeout)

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
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bot_sessions (
                    session_key TEXT PRIMARY KEY,
                    messages_json TEXT NOT NULL,
                    turns_json TEXT NOT NULL DEFAULT '[]',
                    memory_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_session_runs (
                    session_key TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_runs (
                    run_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    contract_id TEXT NOT NULL,
                    session_key TEXT,
                    status TEXT NOT NULL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    events_json TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    response_json TEXT,
                    contract_json TEXT NOT NULL DEFAULT '{}',
                    resumed_from TEXT,
                    resume_attempts INTEGER NOT NULL DEFAULT 0,
                    termination_reason TEXT,
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    admission_state TEXT NOT NULL DEFAULT 'open'
                );
                CREATE TABLE IF NOT EXISTS bot_reply_outbox (
                    delivery_key TEXT PRIMARY KEY,
                    channel TEXT NOT NULL,
                    session_key TEXT,
                    run_id TEXT,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT NOT NULL,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    delivered_at TEXT,
                    receipt_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS bot_lane_leases (
                    lane TEXT NOT NULL,
                    lease_id TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY (lane, lease_id)
                );
                """
            )
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_sessions)")}
            if "turns_json" not in columns:
                conn.execute("ALTER TABLE bot_sessions ADD COLUMN turns_json TEXT NOT NULL DEFAULT '[]'")
            if "memory_json" not in columns:
                conn.execute("ALTER TABLE bot_sessions ADD COLUMN memory_json TEXT NOT NULL DEFAULT '{}'")
            run_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_runs)")}
            reply_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_reply_outbox)")}
            if "receipt_json" not in reply_columns:
                conn.execute("BEGIN IMMEDIATE")
                if "receipt_json" not in {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_reply_outbox)")}:
                    conn.execute("ALTER TABLE bot_reply_outbox ADD COLUMN receipt_json TEXT NOT NULL DEFAULT '{}'")
                conn.commit()
            if "authorization_json" not in reply_columns:
                conn.execute("BEGIN IMMEDIATE")
                if "authorization_json" not in {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_reply_outbox)")}:
                    conn.execute("ALTER TABLE bot_reply_outbox ADD COLUMN authorization_json TEXT")
                conn.commit()
            if "replay_until" not in reply_columns:
                conn.execute("BEGIN IMMEDIATE")
                reply_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_reply_outbox)")}
                if "replay_until" not in reply_columns:
                    conn.execute("ALTER TABLE bot_reply_outbox ADD COLUMN replay_until TEXT")
                    # Legacy attempts have no proven provider replay window; keep their evidence.
                    conn.execute(
                        """UPDATE bot_reply_outbox SET last_error = 'delivery_outcome_unknown',
                           status = CASE WHEN status = 'delivering' THEN status ELSE 'delivery_unknown' END
                           WHERE channel = 'feishu' AND attempt_count > 0 AND replay_until IS NULL
                             AND status IN ('pending', 'retryable_failed', 'delivering')"""
                    )
            for column, definition in (("lease_id", "TEXT"), ("deadline_at", "TEXT"), ("progress_json", "TEXT NOT NULL DEFAULT '{}'")):
                if column not in run_columns:
                    conn.execute(f"ALTER TABLE bot_runs ADD COLUMN {column} {definition}")
            conn.execute("CREATE INDEX IF NOT EXISTS bot_runs_progress_owner ON bot_runs(json_extract(progress_json, '$.owner_scope'), started_at)")
            from src.application.bot.memory import ensure_schema
            ensure_schema(conn)
            if "contract_json" not in run_columns:
                conn.execute("ALTER TABLE bot_runs ADD COLUMN contract_json TEXT NOT NULL DEFAULT '{}'")
            if "resumed_from" not in run_columns:
                conn.execute("ALTER TABLE bot_runs ADD COLUMN resumed_from TEXT")
            if "resume_attempts" not in run_columns:
                conn.execute("ALTER TABLE bot_runs ADD COLUMN resume_attempts INTEGER NOT NULL DEFAULT 0")
            if "termination_reason" not in run_columns:
                conn.execute("ALTER TABLE bot_runs ADD COLUMN termination_reason TEXT")
            _scrub_terminal_replies(conn)
            if "metrics_json" not in run_columns:
                conn.execute("ALTER TABLE bot_runs ADD COLUMN metrics_json TEXT NOT NULL DEFAULT '{}'")
            if "admission_state" not in run_columns:
                conn.execute(
                    "ALTER TABLE bot_runs ADD COLUMN admission_state TEXT NOT NULL DEFAULT 'open'"
                )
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


__all__ = ["BotHostStore"]
