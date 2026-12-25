from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import uuid4

from src.application.agent_tool_contracts import AgentToolError, mask_path
from src.application.agent_tool_config import repo_base
from src.application.analysis_routing import (
    REDACTED_ANALYSIS_CONTROL,
    REDACTED_PLACEHOLDERS,
    is_sensitive_audit_row,
    is_valid_sha256_hex,
    sanitize_sensitive_audit_response,
    sanitize_sensitive_control_payload,
    sanitize_sensitive_reply_receipt,
    sha256_utf8,
)
from src.application.inbound_audit_paths import (
    default_audit_db_path as _default_audit_db_path,
    inbound_sqlite_error,
)
from src.application.settings import build_effective_env
from src.infrastructure.private_storage import (
    connect_private_sqlite,
    private_path,
    validate_private_sqlite_target,
)
from src.infrastructure.io_utils import utc_now as utc_now_iso
from src.application.payload_helpers import optional_text as _optional_str


_STATUS_SQLITE_TIMEOUT_SECONDS = 2.0
_STATUS_SQLITE_RETRY_DELAYS = (0.1, 0.2)
_SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"
_initialized_schemas: dict[Path, tuple[int, int, int, int]] = {}


def _audit_schema_header_token(path: Path) -> tuple[int, int, int, int] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size < 100:
            return None
        header = os.read(fd, 100)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(header) < 100 or header[:16] != _SQLITE_HEADER_MAGIC:
        return None
    schema_cookie = int.from_bytes(header[40:44], "big")
    if schema_cookie <= 0:
        return None
    if (path.parent / f"{path.name}-wal").exists():
        return None
    page_size = int.from_bytes(header[16:18], "big")
    return (info.st_dev, info.st_ino, schema_cookie, page_size)


def default_audit_db_path(
    *, repo_root: str | Path | None = None, environ: Mapping[str, str] | None = None,
) -> Path:
    effective_root = repo_root if repo_root is not None else repo_base()
    effective_env = environ if environ is not None else build_effective_env(repo_root=repo_root).values
    return _default_audit_db_path(repo_root=effective_root, environ=effective_env)


def build_command_id(*, channel: str, sender_id: str, message_id: str | None, text: str) -> str:
    message_ref = str(message_id or "").strip() or f"local:{uuid4().hex}"
    source = "\x1f".join(
        [
            str(channel or "").strip().lower(),
            str(sender_id or "").strip(),
            message_ref,
            str(text or "").strip(),
        ]
    )
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]
    return f"in_{digest}"


class InboundAuditStore:
    def __init__(self, path: str | Path | None = None, *, deadline_monotonic: float | None = None) -> None:
        self.path = private_path(path) if path else default_audit_db_path()
        self.deadline_monotonic = deadline_monotonic

    def find_by_message(self, *, channel: str, message_id: str | None, command_id: str | None = None) -> dict[str, Any] | None:
        normalized_message_id = str(message_id or "").strip()
        normalized_channel = str(channel or "").strip().lower() or "local"
        if normalized_message_id:
            self._ensure_schema()
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT *
                    FROM inbound_command_audit
                    WHERE channel = ? AND message_id = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (normalized_channel, normalized_message_id),
                ).fetchone()
            return _row_to_dict(row)
        normalized_command_id = str(command_id or "").strip()
        if not normalized_command_id:
            return None
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM inbound_command_audit
                WHERE channel = ? AND command_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (normalized_channel, normalized_command_id),
            ).fetchone()
        return _row_to_dict(row)

    def latest_for_status(self) -> dict[str, Any] | None:
        """Read the latest audit row without running the inbound writer's schema setup."""
        for retry_delay in (*_STATUS_SQLITE_RETRY_DELAYS, None):
            try:
                return self._read_latest_for_status()
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                if retry_delay is None or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                time.sleep(retry_delay)

    def _read_latest_for_status(self) -> dict[str, Any] | None:
        validate_private_sqlite_target(self.path)
        with closing(sqlite3.connect(
            self.path.as_uri() + "?mode=ro", uri=True, timeout=_STATUS_SQLITE_TIMEOUT_SECONDS,
        )) as conn:
            conn.row_factory = sqlite3.Row
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbound_command_audit'",
            ).fetchone() is None:
                return None
            # Sort only timestamps and IDs. Fetch the large response payload once.
            row = conn.execute(
                """
                SELECT * FROM inbound_command_audit
                WHERE id = (
                    SELECT id FROM inbound_command_audit
                    ORDER BY created_at DESC, id DESC LIMIT 1
                )
                """,
            ).fetchone()
            return _row_to_dict(row)

    def list_recent(
        self,
        *,
        channel: str | None = None,
        sender_id: str | None = None,
        conversation_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        self._ensure_schema()
        where: list[str] = []
        params: list[Any] = []
        normalized_channel = str(channel or "").strip().lower()
        normalized_sender = str(sender_id or "").strip()
        normalized_conversation = str(conversation_id or "").strip()
        if normalized_channel:
            where.append("channel = ?")
            params.append(normalized_channel)
        if normalized_sender:
            where.append("sender_id = ?")
            params.append(normalized_sender)
        if normalized_conversation:
            where.append("conversation_id = ?")
            params.append(normalized_conversation)
        params.append(max(1, min(int(limit or 20), 200)))
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM inbound_command_audit
                {where_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = _row_to_dict(row)
            if item is not None:
                out.append(item)
        return out

    def record_result(self, record: dict[str, Any]) -> None:
        self._ensure_schema()
        with self._transaction() as conn:
            _insert_record(conn, record, conflict_noop=True)

    def claim_message(self, record: dict[str, Any]) -> dict[str, Any]:
        """Acquire execution once; an existing claim is never taken over."""
        self._ensure_schema()
        with self._transaction() as conn:
            if record.get("message_id"):
                row = conn.execute(
                    "SELECT * FROM inbound_command_audit WHERE channel=? AND message_id=?",
                    (record["channel"], record["message_id"]),
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM inbound_command_audit WHERE command_id=?",
                                   (record["command_id"],)).fetchone()
            if row is not None:
                return {"claimed": False, "existing": _row_to_dict(row)}
            _assert_no_analysis_control_conflict(conn, record)
            token = uuid4().hex
            _insert_record(conn, record, execution_state="processing", execution_token=token)
            return {"claimed": True, "token": token}

    def complete_message(self, record: dict[str, Any], token: str) -> bool:
        self._ensure_schema()
        values = _record_values(record)
        _validate_sensitive_record_values(values)
        command_id = values.pop("command_id")
        # Reserve a minimum lock-wait floor so terminal persistence never drops on timeout=0.0 SQLITE_BUSY.
        with self._transaction(min_timeout=2.0) as conn:
            updated = conn.execute(
                "UPDATE inbound_command_audit SET " + ", ".join(f"{key}=?" for key in values)
                + ", execution_state='completed' WHERE command_id=? AND execution_token=? AND execution_state='processing'",
                (*values.values(), command_id, token),
            )
            return updated.rowcount == 1

    def interrupt_message(self, *, command_id: str, token: str, response: dict[str, Any]) -> bool:
        self._ensure_schema()
        with self._transaction(min_timeout=2.0) as conn:
            row = conn.execute(
                "SELECT raw_text, decision FROM inbound_command_audit WHERE command_id = ?",
                (command_id,),
            ).fetchone()
            stored_response = (
                sanitize_sensitive_audit_response(response)
                if (row is not None and is_sensitive_audit_row(raw_text=row["raw_text"], decision=row["decision"]))
                else response
            )
            updated = conn.execute(
                "UPDATE inbound_command_audit SET execution_state='incomplete', result_ok=0, "
                "decision='incomplete', error_code='INBOUND_INCOMPLETE', response_json=?, finished_at=? "
                "WHERE command_id=? AND execution_token=? AND execution_state='processing'",
                (_json(stored_response), utc_now_iso(), command_id, token),
            )
            return updated.rowcount == 1

    @contextmanager
    def _transaction(self, *, min_timeout: float = 0.0):
        try:
            with self._connect(min_timeout=min_timeout) as conn:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        except (OSError, sqlite3.Error) as exc:
            raise inbound_sqlite_error(self.path, exc) from exc

    def record_analysis_control_once(
        self, *, channel: str, sender_id: str, conversation_id: str | None,
        message_id: str, text: str, scope: str,
        resolve: Callable[[sqlite3.Connection], dict[str, Any]],
        claim_command_id: str | None = None, claim_token: str | None = None,
        claim_authorization: dict[str, Any] | None = None,
        raw_text_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Bind one provider message to its cancellation target and CAS outcome without retaining raw text."""
        if raw_text_sha256 is not None:
            if not is_valid_sha256_hex(raw_text_sha256):
                raise AgentToolError(code="INPUT_ERROR", message="analysis control requires a valid sha256 digest")
            digest = raw_text_sha256
        elif isinstance(text, str) and text and text not in REDACTED_PLACEHOLDERS:
            digest = sha256_utf8(text)
        else:
            raise AgentToolError(code="INPUT_ERROR", message="analysis control requires trusted raw text")

        self._ensure_schema()
        control_channel = f"{channel}:analysis_control"
        command_id = build_command_id(channel=control_channel, sender_id=sender_id,
            message_id=message_id, text=digest)
        with self._transaction() as conn:
            if self.deadline_monotonic is not None and time.monotonic() >= self.deadline_monotonic:
                raise AgentToolError(code="BUDGET_EXHAUSTED", message="analysis control deadline exceeded")
            row = conn.execute(
                "SELECT sender_id, conversation_id, raw_text, raw_text_sha256, response_json "
                "FROM inbound_command_audit WHERE channel = ? AND message_id = ?",
                (control_channel, message_id),
            ).fetchone()
            if row is not None:
                result = json.loads(row["response_json"])
                if row["sender_id"] != sender_id or row["conversation_id"] != conversation_id or result.get("scope") != scope:
                    raise AgentToolError(code="PERMISSION_DENIED", message="analysis control identity conflict")
                existing_digest = row["raw_text_sha256"]
                if existing_digest:
                    if not (is_valid_sha256_hex(existing_digest) and existing_digest == digest):
                        raise AgentToolError(code="PERMISSION_DENIED", message="analysis control payload conflict")
                else:
                    legacy_raw = str(row["raw_text"] or "")
                    if not legacy_raw or legacy_raw in REDACTED_PLACEHOLDERS or sha256_utf8(legacy_raw) != digest:
                        raise AgentToolError(code="PERMISSION_DENIED", message="analysis control payload conflict")
                return {**result, "duplicate": True}
            original = conn.execute("SELECT * FROM inbound_command_audit WHERE channel=? AND message_id=?",
                (channel, message_id)).fetchone()
            has_proof = claim_command_id is not None or claim_token is not None or claim_authorization is not None
            if original is not None:
                if original["sender_id"] != sender_id:
                    raise AgentToolError(code="PERMISSION_DENIED", message="analysis control identity conflict")
                if original["execution_state"] != "processing" or not has_proof:
                    return {"status": "already_processed", "target_run_id": None, "scope": scope, "duplicate": True}
                frozen = json.loads(original["replay_authorization_json"] or "null")
                original_digest = original["raw_text_sha256"]
                if original_digest:
                    text_matches = is_valid_sha256_hex(original_digest) and original_digest == digest
                else:
                    legacy_raw = str(original["raw_text"] or "")
                    text_matches = bool(legacy_raw) and legacy_raw not in REDACTED_PLACEHOLDERS and sha256_utf8(legacy_raw) == digest
                if not (claim_token and claim_command_id and original["execution_token"] == claim_token
                        and original["command_id"] == claim_command_id
                        and original["conversation_id"] == (conversation_id or f"{channel}:{sender_id}")
                        and text_matches and frozen == claim_authorization):
                    raise AgentToolError(code="PERMISSION_DENIED", message="analysis control claim conflict")
            elif has_proof:
                raise AgentToolError(code="PERMISSION_DENIED", message="analysis control claim missing")
            result = {**resolve(conn), "scope": scope}
            now = utc_now_iso()
            conn.execute("""INSERT INTO inbound_command_audit
                (command_id, channel, sender_id, conversation_id, message_id, raw_text, raw_text_sha256,
                 decision, result_ok, response_json, created_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'analysis_control', 1, ?, ?, ?)""",
                (command_id, control_channel, sender_id, conversation_id, message_id,
                 REDACTED_ANALYSIS_CONTROL, digest, _json(result), now, now))
            if self.deadline_monotonic is not None and time.monotonic() >= self.deadline_monotonic:
                raise AgentToolError(code="BUDGET_EXHAUSTED", message="analysis control deadline exceeded")
            return {**result, "duplicate": False}

    def update_response(self, *, command_id: str, response: dict[str, Any], expected_response: dict[str, Any]) -> None:
        normalized_command_id = str(command_id or "").strip()
        if not normalized_command_id:
            return
        self._ensure_schema()
        with self._connect(min_timeout=2.0) as conn:
            row = conn.execute(
                "SELECT raw_text, decision FROM inbound_command_audit WHERE command_id = ?",
                (normalized_command_id,),
            ).fetchone()
            if row is not None and is_sensitive_audit_row(raw_text=row["raw_text"], decision=row["decision"]):
                response = sanitize_sensitive_audit_response(response)
                expected_response = sanitize_sensitive_audit_response(expected_response)
            conn.execute(
                """
                UPDATE inbound_command_audit
                SET response_json = ?,
                    finished_at = ?
                WHERE command_id = ? AND response_json = ? AND execution_state = 'completed'
                """,
                (_json(response), utc_now_iso(), normalized_command_id, _json(expected_response)),
            )

    def replay_authorization(self, command_id: str) -> dict[str, Any] | None:
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute("SELECT replay_authorization_json FROM inbound_command_audit WHERE command_id=?",
                               (command_id,)).fetchone()
        return _loads_object(row[0]) if row and row[0] else None

    def merge_response_data(
        self, *, command_id: str, data: dict[str, Any], reply_delivery_key: str | None = None,
    ) -> bool:
        normalized_command_id = str(command_id or "").strip()
        if not normalized_command_id or not isinstance(data, dict) or not data:
            return False
        if not self.path.exists():
            return False
        self._ensure_schema()
        with self._transaction() as conn:
            if reply_delivery_key:
                row = conn.execute(
                    "SELECT status FROM bot_reply_outbox WHERE delivery_key = ?",
                    (reply_delivery_key,),
                ).fetchone()
                # Successful settlement already wrote the receipt atomically. A
                # delayed initial handler must not replace it with its failure.
                if row is not None and row["status"] == "delivered":
                    return False
            return self.merge_response_data_in_transaction(conn, command_id=normalized_command_id, data=data)

    @staticmethod
    def merge_response_data_in_transaction(
        conn: sqlite3.Connection, *, command_id: str, data: dict[str, Any],
    ) -> bool:
        """Merge completed audit data inside the caller's write transaction."""
        row = conn.execute(
            """
            SELECT raw_text, decision, response_json
            FROM inbound_command_audit
            WHERE command_id = ? AND execution_state = 'completed'
            LIMIT 1
            """,
            (command_id,),
        ).fetchone()
        if row is None:
            return False
        sensitive = is_sensitive_audit_row(raw_text=row["raw_text"], decision=row["decision"])
        response = _loads_object(row["response_json"])
        response_data_raw = response.get("data")
        response_data: dict[str, Any] = dict(response_data_raw) if isinstance(response_data_raw, dict) else {}
        if sensitive:
            safe_merge: dict[str, Any] = {}
            if isinstance(data.get("reply"), dict):
                safe_merge["reply"] = sanitize_sensitive_reply_receipt(data["reply"])
            response_data.update(safe_merge)
            response["data"] = response_data
            response = sanitize_sensitive_audit_response(response)
        else:
            response_data.update(data)
            response["data"] = response_data
        conn.execute(
            """
            UPDATE inbound_command_audit
            SET response_json = ?
            WHERE command_id = ? AND execution_state = 'completed'
            """,
            (_json(response), command_id),
        )
        return True

    def mark_duplicate(self, *, command_id: str, sender_id: str | None = None, decision: str = "idempotent_replay") -> None:
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE inbound_command_audit
                SET duplicate_count = duplicate_count + 1,
                    last_duplicate_at = ?,
                    last_duplicate_sender_id = ?,
                    last_duplicate_decision = ?
                WHERE command_id = ?
                """,
                (utc_now_iso(), _optional_str(sender_id), str(decision or "idempotent_replay"), str(command_id)),
            )

    def _connect(self, *, min_timeout: float = 0.0) -> sqlite3.Connection:
        conn = connect_inbound_sqlite(
            self.path,
            deadline_monotonic=self.deadline_monotonic,
            min_timeout=min_timeout,
        )
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        try:
            try:
                validate_private_sqlite_target(self.path)
            except FileNotFoundError:
                _initialized_schemas.pop(self.path, None)
            else:
                token = _audit_schema_header_token(self.path)
                if token is not None and _initialized_schemas.get(self.path) == token:
                    return
            with closing(self._connect()) as conn, conn:
                validate_private_sqlite_target(self.path)
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS inbound_command_audit (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        command_id TEXT NOT NULL UNIQUE,
                        channel TEXT NOT NULL,
                        sender_id TEXT NOT NULL,
                        conversation_id TEXT,
                        message_id TEXT,
                        raw_text TEXT NOT NULL,
                        raw_text_sha256 TEXT,
                        parser TEXT,
                        intent_name TEXT,
                        tool_name TEXT,
                        tool_payload_json TEXT,
                        control_json TEXT,
                        decision TEXT NOT NULL,
                        result_ok INTEGER NOT NULL DEFAULT 0,
                        error_code TEXT,
                        response_json TEXT,
                        duplicate_count INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL,
                        last_duplicate_at TEXT,
                        last_duplicate_sender_id TEXT,
                        last_duplicate_decision TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_inbound_audit_message
                    ON inbound_command_audit(channel, message_id)
                    WHERE message_id IS NOT NULL AND message_id != ''
                    """
                )
                _ensure_column(conn, "last_duplicate_sender_id", "TEXT")
                _ensure_column(conn, "last_duplicate_decision", "TEXT")
                _ensure_column(conn, "conversation_id", "TEXT")
                _ensure_column(conn, "control_json", "TEXT")
                _ensure_column(conn, "replay_authorization_json", "TEXT")
                _ensure_column(conn, "execution_state", "TEXT NOT NULL DEFAULT 'completed'")
                _ensure_column(conn, "execution_token", "TEXT")
                _ensure_column(conn, "execution_expires_at_utc", "TEXT")
                _ensure_column(conn, "raw_text_sha256", "TEXT")
            token = _audit_schema_header_token(self.path)
            if token is not None:
                _initialized_schemas[self.path] = token
            else:
                _initialized_schemas.pop(self.path, None)
        except (OSError, sqlite3.Error) as exc:
            raise inbound_sqlite_error(self.path, exc) from exc


def _record_values(record: dict[str, Any]) -> dict[str, Any]:
    raw_text = str(record.get("raw_text") or "")
    decision = str(record.get("decision") or "")
    sensitive = is_sensitive_audit_row(raw_text=raw_text, decision=decision)
    tool_payload = None if sensitive else record.get("tool_payload")
    control = (
        sanitize_sensitive_control_payload(record.get("control"))
        if sensitive
        else record.get("control")
    )
    response = (
        sanitize_sensitive_audit_response(record.get("response"))
        if sensitive
        else record.get("response")
    )
    return {
        "command_id": str(record.get("command_id") or ""),
        "channel": str(record.get("channel") or ""),
        "sender_id": str(record.get("sender_id") or ""),
        "conversation_id": _optional_str(record.get("conversation_id")),
        "message_id": _optional_str(record.get("message_id")),
        "raw_text": raw_text,
        "raw_text_sha256": _optional_str(record.get("raw_text_sha256")),
        "parser": _optional_str(record.get("parser")),
        "intent_name": _optional_str(record.get("intent_name")),
        "tool_name": _optional_str(record.get("tool_name")),
        "tool_payload_json": _json(tool_payload),
        "control_json": _json(control),
        "decision": decision,
        "result_ok": 1 if bool(record.get("result_ok")) else 0,
        "error_code": _optional_str(record.get("error_code")),
        "response_json": _json(response),
        "created_at": str(record.get("created_at") or utc_now_iso()),
        "finished_at": str(record.get("finished_at") or utc_now_iso()),
        "replay_authorization_json": _json(record["replay_authorization"]) if record.get("replay_authorization") else None,
    }


def _assert_no_analysis_control_conflict(conn: sqlite3.Connection, record: dict[str, Any]) -> None:
    channel = str(record.get("channel") or "").strip().lower()
    message_id = _optional_str(record.get("message_id"))
    if not channel or not message_id or channel.endswith(":analysis_control"):
        return
    control_channel = f"{channel}:analysis_control"
    ctrl = conn.execute(
        "SELECT sender_id, conversation_id, raw_text, raw_text_sha256, response_json "
        "FROM inbound_command_audit WHERE channel = ? AND message_id = ? LIMIT 1",
        (control_channel, message_id),
    ).fetchone()
    if ctrl is None:
        return
    sender_id = str(record.get("sender_id") or "")
    conversation_id = _optional_str(record.get("conversation_id"))
    if ctrl["sender_id"] != sender_id or _optional_str(ctrl["conversation_id"]) != conversation_id:
        raise AgentToolError(
            code="PERMISSION_DENIED",
            message="analysis control identity conflict",
        )
    incoming_digest = _optional_str(record.get("raw_text_sha256"))
    if not is_valid_sha256_hex(incoming_digest):
        candidate_digest = _optional_str(record.get("_claim_text_sha256"))
        if is_valid_sha256_hex(candidate_digest):
            incoming_digest = candidate_digest
        else:
            raw_text = str(record.get("raw_text") or "")
            incoming_digest = (
                sha256_utf8(raw_text)
                if raw_text and raw_text not in REDACTED_PLACEHOLDERS
                else None
            )
    ctrl_digest = _optional_str(ctrl["raw_text_sha256"])
    if ctrl_digest:
        digest_ok = is_valid_sha256_hex(ctrl_digest) and incoming_digest is not None and ctrl_digest == incoming_digest
    else:
        legacy_raw = str(ctrl["raw_text"] or "")
        digest_ok = (
            bool(legacy_raw)
            and legacy_raw not in REDACTED_PLACEHOLDERS
            and incoming_digest is not None
            and sha256_utf8(legacy_raw) == incoming_digest
        )
    if not digest_ok:
        raise AgentToolError(
            code="PERMISSION_DENIED",
            message="analysis control payload conflict",
        )
    auth = record.get("replay_authorization")
    if not isinstance(auth, dict) or not auth.get("scope"):
        raise AgentToolError(
            code="PERMISSION_DENIED",
            message="analysis control scope unavailable",
        )


def _validate_sensitive_record_values(values: dict[str, Any]) -> None:
    if is_sensitive_audit_row(raw_text=values.get("raw_text"), decision=values.get("decision")):
        if not is_valid_sha256_hex(values.get("raw_text_sha256")):
            raise AgentToolError(
                code="INPUT_ERROR",
                message="sensitive inbound audit row requires a valid 64-hex raw_text_sha256",
            )


def _insert_record(conn: sqlite3.Connection, record: dict[str, Any], *,
                   execution_state: str = "completed", execution_token: str | None = None,
                   conflict_noop: bool = False) -> None:
    _assert_no_analysis_control_conflict(conn, record)
    values = _record_values(record)
    _validate_sensitive_record_values(values)
    values.update(execution_state=execution_state, execution_token=execution_token,
                  execution_expires_at_utc=record.get("execution_expires_at_utc"))
    conflict = (" ON CONFLICT(channel, message_id) WHERE message_id IS NOT NULL AND message_id != '' DO NOTHING"
                if conflict_noop else "")
    cursor = conn.execute("INSERT INTO inbound_command_audit (" + ", ".join(values) + ") VALUES ("
                         + ", ".join("?" for _ in values) + ")" + conflict, tuple(values.values()))
    if conflict_noop and cursor.rowcount == 0:
        conn.execute("UPDATE inbound_command_audit SET duplicate_count=duplicate_count+1, "
                     "last_duplicate_at=?, last_duplicate_sender_id=?, last_duplicate_decision=? "
                     "WHERE channel=? AND message_id=?",
                     (utc_now_iso(), record.get("sender_id"), record.get("decision"),
                      record.get("channel"), record.get("message_id")))


def connect_inbound_sqlite(
    path: Path,
    *,
    deadline_monotonic: float | None = None,
    min_timeout: float = 0.0,
) -> sqlite3.Connection:
    try:
        floor = max(0.0, min(5.0, float(min_timeout)))
        timeout = 5.0 if deadline_monotonic is None else max(floor, min(5.0, deadline_monotonic - time.monotonic()))
        conn = connect_private_sqlite(path, timeout=timeout)
        try:
            conn.execute("PRAGMA secure_delete = ON")
        except BaseException:
            conn.close()
            raise
        return conn
    except (OSError, sqlite3.Error) as exc:
        raise inbound_sqlite_error(path, exc) from exc


def _json(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, sort_keys=True)


def _loads_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    try:
        loaded = json.loads(str(value or "{}"))
    except Exception:
        return {}
    return dict(loaded) if isinstance(loaded, dict) else {}


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def _ensure_column(conn: sqlite3.Connection, name: str, column_type: str) -> None:
    rows = conn.execute("PRAGMA table_info(inbound_command_audit)").fetchall()
    existing = {str(row[1]) for row in rows}
    if name not in existing:
        conn.execute(f"ALTER TABLE inbound_command_audit ADD COLUMN {name} {column_type}")
