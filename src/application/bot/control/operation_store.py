from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.application.bot.control.audit import connect_inbound_sqlite, default_audit_db_path, inbound_sqlite_error, utc_now_iso
from src.application.bot.control.operation_signature import sign_operation_fields
from src.infrastructure.private_storage import private_path
from src.application.payload_helpers import optional_text as _optional_str


class InboundOperationStore:
    def __init__(self, path: str | Path | None = None, *, deadline_monotonic: float | None = None) -> None:
        self.path = private_path(path) if path else default_audit_db_path()
        self.deadline_monotonic = deadline_monotonic

    def save_preview(
        self,
        *,
        operation_id: str,
        command_id: str,
        channel: str,
        sender_id: str,
        operation_type: str,
        payload_hash: str,
        payload: dict[str, Any],
        preview: dict[str, Any],
        ttl_seconds: int,
        conversation_id: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        if operation_type == "trade_attribution" and not str(conversation_id or "").strip():
            raise ValueError("trade attribution requires conversation_id")
        self._ensure_schema()
        now = created_at or utc_now_iso()
        expires_at = (datetime.fromisoformat(now) + timedelta(seconds=max(1, int(ttl_seconds)))).isoformat()
        operation_for_signature = {
            "operation_id": str(operation_id),
            "command_id": str(command_id),
            "channel": str(channel),
            "sender_id": str(sender_id),
            "conversation_id": _optional_str(conversation_id),
            "operation_type": str(operation_type),
            "payload_hash": str(payload_hash),
            "created_at": str(now),
            "expires_at": str(expires_at),
        }
        signature = sign_operation_fields(operation=operation_for_signature)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO inbound_pending_operations (
                    operation_id,
                    command_id,
                    channel,
                    sender_id,
                    conversation_id,
                    operation_type,
                    status,
                    payload_hash,
                    payload_json,
                    preview_json,
                    signature_version,
                    signature,
                    created_at,
                    expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'previewed', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(operation_id) DO NOTHING
                """,
                (
                    str(operation_id),
                    str(command_id),
                    str(channel),
                    str(sender_id),
                    _optional_str(conversation_id),
                    str(operation_type),
                    str(payload_hash),
                    _json(payload),
                    _json(preview),
                    signature["signature_version"],
                    signature["signature"],
                    str(now),
                    str(expires_at),
                ),
            )
        existing = self.get(operation_id)
        if existing is None:
            raise RuntimeError(f"failed to save inbound operation: {operation_id}")
        if operation_type == "trade_attribution" and any(
            existing.get(key) != operation_for_signature.get(key)
            for key in ("command_id", "channel", "sender_id", "conversation_id", "operation_type", "payload_hash")
        ):
            raise ValueError("immutable trade attribution preview identity conflicts")
        return existing

    def get(self, operation_id: str) -> dict[str, Any] | None:
        normalized = str(operation_id or "").strip()
        if not normalized:
            return None
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM inbound_pending_operations
                WHERE operation_id = ?
                LIMIT 1
                """,
                (normalized,),
            ).fetchone()
        return _row_to_operation(row)

    def list_attribution_recovery_operations(self, *, after: str = "") -> list[dict[str, Any]]:
        self._ensure_schema()
        with self._connect() as conn:
            rows = conn.execute("""SELECT * FROM inbound_pending_operations
                WHERE operation_type = 'trade_attribution' AND status IN ('confirmed', 'running', 'failed')
                  AND operation_id > ? ORDER BY operation_id LIMIT 100""", (after,)).fetchall()
        return [operation for row in rows if (operation := _row_to_operation(row)) is not None]

    def list_expiry_batch_operations(
        self, *, command_id: str, channel: str, sender_id: str,
        conversation_id: str | None,
    ) -> list[dict[str, Any]]:
        """Read the complete scoped batch, including terminal/expired children."""
        self.reconcile_stale_operations()
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM inbound_pending_operations
                WHERE command_id = ? AND channel = ? AND sender_id = ?
                  AND COALESCE(conversation_id, '') = ?
                  AND operation_type = 'manual_expiry'
                ORDER BY created_at, operation_id""",
                (command_id, channel, sender_id, str(conversation_id or "")),
            ).fetchall()
        return [operation for row in rows if (operation := _row_to_operation(row)) is not None]

    def list_pending_operations(
        self,
        *,
        channel: str | None = None,
        sender_id: str | None = None,
        conversation_id: str | None = None,
        operation_types: set[str] | frozenset[str] | None = None,
        include_expired: bool = False,
        now: datetime | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        self.reconcile_stale_operations(now=now)
        normalized_types = {str(item).strip() for item in (operation_types or set()) if str(item).strip()}
        statuses = {"previewed", "expired"} if include_expired else {"previewed"}
        operations = self._list_operations(
            channel=channel,
            sender_id=sender_id,
            conversation_id=conversation_id,
            operation_types=normalized_types,
            statuses=statuses,
            limit=limit,
        )
        out: list[dict[str, Any]] = []
        for operation in operations:
            expired = str(operation.get("status") or "").strip() == "expired" or operation_is_expired(operation, now=now)
            if expired and not include_expired:
                continue
            summary = _operation_summary(operation)
            summary["status"] = "expired" if expired else str(operation.get("status") or "previewed")
            out.append(summary)
        return out

    def resolve_pending_operation(
        self,
        *,
        channel: str,
        sender_id: str,
        operation_types: set[str] | frozenset[str],
        conversation_id: str | None = None,
        explicit_operation_id: str | None = None,
        allow_expired: bool = False,
        now: datetime | None = None,
        recoverable_statuses: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        self.reconcile_stale_operations(now=now)
        normalized_types = {str(item).strip() for item in operation_types if str(item).strip()}
        operation_id = str(explicit_operation_id or "").strip()
        if operation_id:
            operation = self.get(operation_id)
            resolution = {
                "operation_resolution": "explicit",
                "operation_id": operation_id,
                "candidate_operations": [],
            }
            if operation is None:
                return {**resolution, "status": "not_found", "operation": None}
            validation = _validate_pending_operation(
                operation,
                channel=channel,
                sender_id=sender_id,
                conversation_id=conversation_id,
                operation_types=normalized_types,
                allow_expired=allow_expired,
                now=now,
                recoverable_statuses=recoverable_statuses,
            )
            return {**resolution, **validation, "operation": operation}

        candidate_statuses = {"previewed", "expired"} if allow_expired else {"previewed"}
        candidate_statuses |= recoverable_statuses - {"applied"}
        candidates = self._list_operations(
            channel=channel,
            sender_id=sender_id,
            conversation_id=conversation_id,
            operation_types=normalized_types,
            statuses=candidate_statuses,
        )
        active: list[dict[str, Any]] = []
        expired: list[dict[str, Any]] = []
        for operation in candidates:
            if operation.get("status") in recoverable_statuses:
                active.append(operation)
                continue
            if str(operation.get("status") or "").strip() == "expired" or operation_is_expired(operation, now=now):
                if allow_expired:
                    active.append(operation)
                else:
                    expired.append(operation)
            else:
                active.append(operation)

        resolution = {
            "operation_resolution": "latest_pending",
            "operation_id": None,
            "candidate_operations": [_operation_summary(item) for item in active],
        }
        if len(active) == 1:
            operation = active[0]
            return {
                **resolution,
                "status": "resolved",
                "operation_id": str(operation.get("operation_id") or ""),
                "operation": operation,
            }
        if len(active) > 1:
            return {**resolution, "status": "ambiguous", "operation": None}
        if expired:
            operation = expired[0]
            return {
                **resolution,
                "status": "expired",
                "operation_id": str(operation.get("operation_id") or ""),
                "operation": operation,
                "candidate_operations": [_operation_summary(item) for item in expired],
            }
        return {**resolution, "status": "none", "operation": None}

    def reconcile_stale_operations(
        self,
        *,
        now: datetime | None = None,
        confirmed_timeout_seconds: int = 3600,
        running_timeout_seconds: int = 3600,
    ) -> dict[str, int]:
        self._ensure_schema()
        effective_now = now or datetime.now(timezone.utc)
        expired_previewed = self.expire_previewed_operations(now=effective_now)
        failed_stale = self._fail_stale_active_operations(
            now=effective_now,
            confirmed_timeout_seconds=confirmed_timeout_seconds,
            running_timeout_seconds=running_timeout_seconds,
        )
        return {
            "expired_previewed": expired_previewed,
            "failed_stale": failed_stale,
        }

    def expire_previewed_operations(self, *, now: datetime | None = None) -> int:
        self._ensure_schema()
        expired_ids: list[str] = []
        effective_now = now or datetime.now(timezone.utc)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM inbound_pending_operations
                WHERE status = 'previewed'
                """
            ).fetchall()
            for row in rows:
                operation = _row_to_operation(row)
                if operation is None or not operation_is_expired(operation, now=effective_now):
                    continue
                operation_id = str(operation.get("operation_id") or "").strip()
                if operation_id:
                    expired_ids.append(operation_id)
            if not expired_ids:
                return 0
            expired_at = effective_now.astimezone(timezone.utc).isoformat()
            result_json = _json(
                {
                    "status": "expired",
                    "reason": "confirmation_ttl_expired",
                    "expired_at": expired_at,
                }
            )
            placeholders = ",".join("?" for _ in expired_ids)
            cursor = conn.execute(
                f"""
                UPDATE inbound_pending_operations
                SET status = 'expired',
                    result_json = COALESCE(result_json, ?)
                WHERE status = 'previewed'
                  AND operation_id IN ({placeholders})
                """,
                (result_json, *expired_ids),
            )
            return int(cursor.rowcount or 0)

    def _fail_stale_active_operations(
        self,
        *,
        now: datetime,
        confirmed_timeout_seconds: int,
        running_timeout_seconds: int,
    ) -> int:
        stale_operations: list[dict[str, Any]] = []
        effective_now = _as_utc(now)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM inbound_pending_operations
                WHERE status IN ('confirmed', 'running')
                  AND operation_type NOT IN (
                      'trade_attribution', 'manual_open', 'manual_close',
                      'manual_assignment', 'manual_expiry', 'assignment_reserve'
                  )
                """
            ).fetchall()
            for row in rows:
                operation = _row_to_operation(row)
                if operation is None or not _operation_is_stale_active(
                    operation,
                    now=effective_now,
                    confirmed_timeout_seconds=confirmed_timeout_seconds,
                    running_timeout_seconds=running_timeout_seconds,
                ):
                    continue
                stale_operations.append(operation)
            if not stale_operations:
                return 0
            failed_at = effective_now.isoformat()
            updated = 0
            for operation in stale_operations:
                operation_id = str(operation.get("operation_id") or "").strip()
                previous_status = str(operation.get("status") or "").strip()
                if not operation_id or previous_status not in {"confirmed", "running"}:
                    continue
                result_json = _json(
                    {
                        "operation_id": operation_id,
                        "operation_type": operation.get("operation_type"),
                        "status": "failed",
                        "reason": "operation_stale_after_confirmation",
                        "previous_status": previous_status,
                        "failed_at": failed_at,
                    }
                )
                cursor = conn.execute(
                    """
                    UPDATE inbound_pending_operations
                    SET status = 'failed',
                        result_json = ?
                    WHERE operation_id = ?
                      AND status = ?
                    """,
                    (result_json, operation_id, previous_status),
                )
                updated += int(cursor.rowcount or 0)
            return updated

    def mark_confirmed(
        self, operation_id: str, *, result: dict[str, Any] | None = None,
        expected_payload_hash: str | None = None,
    ) -> bool:
        self._ensure_schema()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_pending_operations
                SET status = 'confirmed',
                    confirmed_at = COALESCE(confirmed_at, ?),
                    result_json = COALESCE(?, result_json)
                WHERE operation_id = ?
                  AND status = 'previewed'
                  AND (? IS NULL OR payload_hash = ?)
                """,
                (utc_now_iso(), _json(result) if result is not None else None, str(operation_id),
                 expected_payload_hash, expected_payload_hash),
            )
            return cursor.rowcount == 1

    def update_preview(
        self,
        operation_id: str,
        *,
        payload_hash: str,
        payload: dict[str, Any],
        preview: dict[str, Any],
    ) -> dict[str, Any]:
        normalized = str(operation_id or "").strip()
        if not normalized:
            raise ValueError("operation_id is required")
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM inbound_pending_operations
                WHERE operation_id = ?
                  AND status = 'previewed'
                LIMIT 1
                """,
                (normalized,),
            ).fetchone()
            operation = _row_to_operation(row)
            if operation is None:
                raise ValueError(f"pending operation is not previewed: {normalized}")
            if operation.get("operation_type") == "trade_attribution":
                raise ValueError("trade attribution preview is immutable")
            operation.update({
                "payload_hash": str(payload_hash),
                "payload": payload,
                "preview": preview,
            })
            signature = sign_operation_fields(operation=operation)
            cursor = conn.execute(
                """
                UPDATE inbound_pending_operations
                SET payload_hash = ?,
                    payload_json = ?,
                    preview_json = ?,
                    signature_version = ?,
                    signature = ?,
                    result_json = NULL
                WHERE operation_id = ?
                  AND status = 'previewed'
                """,
                (
                    str(payload_hash),
                    _json(payload),
                    _json(preview),
                    signature["signature_version"],
                    signature["signature"],
                    normalized,
                ),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"pending operation is not previewed: {normalized}")
        updated = self.get(normalized)
        if updated is None:
            raise RuntimeError(f"failed to load updated inbound operation: {normalized}")
        return updated

    def mark_applied(
        self, operation_id: str, *, result: dict[str, Any],
        expected_payload_hash: str | None = None,
        expected_statuses: tuple[str, ...] | None = None,
    ) -> bool:
        return self._set_status(
            operation_id, "applied", applied_at=utc_now_iso(), result_json=_json(result),
            expected_payload_hash=expected_payload_hash, expected_statuses=expected_statuses,
        )

    def mark_running(self, operation_id: str, *, result: dict[str, Any]) -> bool:
        self._ensure_schema()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_pending_operations
                SET status = 'running',
                    result_json = ?
                WHERE operation_id = ?
                  AND status = 'confirmed'
                """,
                (_json(result), str(operation_id)),
            )
            return cursor.rowcount == 1

    def mark_cancelled(
        self, operation_id: str, *, result: dict[str, Any],
        expected_payload_hash: str | None = None,
        expected_statuses: tuple[str, ...] = ("previewed",),
    ) -> bool:
        return self._set_status(
            operation_id, "cancelled", cancelled_at=utc_now_iso(), result_json=_json(result),
            expected_statuses=expected_statuses, expected_payload_hash=expected_payload_hash,
        )

    def mark_expired(self, operation_id: str, *, result: dict[str, Any]) -> None:
        self._set_status(operation_id, "expired", result_json=_json(result), expected_statuses=("previewed",))

    def mark_failed(
        self,
        operation_id: str,
        *,
        result: dict[str, Any],
        expected_statuses: tuple[str, ...] = ("previewed", "confirmed", "running"),
    ) -> bool:
        return self._set_status(
            operation_id,
            "failed",
            result_json=_json(result),
            expected_statuses=expected_statuses,
        )

    def mark_skipped(self, operation_id: str, *, result: dict[str, Any]) -> bool:
        return self._set_status(operation_id, "skipped", result_json=_json(result), expected_statuses=("running",))

    def mark_terminal_with_outbox(
        self,
        operation_id: str,
        *,
        status: str,
        result: dict[str, Any],
        outbox_id: str,
        outbox_payload: dict[str, Any],
    ) -> bool:
        normalized_status = str(status or "").strip()
        if normalized_status not in {"applied", "failed"}:
            raise ValueError(f"unsupported terminal operation status: {normalized_status}")
        self._ensure_schema()
        now = utc_now_iso()
        applied_at = now if normalized_status == "applied" else None
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_pending_operations
                SET status = ?,
                    applied_at = COALESCE(?, applied_at),
                    result_json = ?
                WHERE operation_id = ?
                  AND status IN ('confirmed', 'running')
                """,
                (
                    normalized_status,
                    applied_at,
                    _json(result),
                    str(operation_id),
                ),
            )
            if cursor.rowcount == 0:
                existing = conn.execute(
                    "SELECT status FROM inbound_pending_operations WHERE operation_id = ?",
                    (str(operation_id),),
                ).fetchone()
                if existing is None or str(existing["status"] or "") != normalized_status:
                    return False
            conn.execute(
                """
                INSERT INTO inbound_operation_outbox (
                    outbox_id,
                    operation_id,
                    kind,
                    status,
                    payload_json,
                    attempts,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, 'upgrade_final_receipt', 'pending', ?, 0, ?, ?)
                ON CONFLICT(outbox_id) DO NOTHING
                """,
                (
                    str(outbox_id),
                    str(operation_id),
                    _json(outbox_payload),
                    now,
                    now,
                ),
            )
            return True

    def get_outbox(self, outbox_id: str) -> dict[str, Any] | None:
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM inbound_operation_outbox WHERE outbox_id = ? LIMIT 1",
                (str(outbox_id),),
            ).fetchone()
        return _row_to_outbox(row)

    def get_operation_outbox(self, operation_id: str, *, kind: str = "upgrade_final_receipt") -> dict[str, Any] | None:
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM inbound_operation_outbox
                WHERE operation_id = ?
                  AND kind = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (str(operation_id), str(kind)),
            ).fetchone()
        return _row_to_outbox(row)

    def claim_outbox(
        self,
        outbox_id: str,
        *,
        now: datetime | None = None,
        lease_seconds: int = 300,
    ) -> dict[str, Any] | None:
        self._ensure_schema()
        claim_time = now or datetime.now(timezone.utc)
        if claim_time.tzinfo is None:
            claim_time = claim_time.replace(tzinfo=timezone.utc)
        now_iso = claim_time.isoformat()
        lease_cutoff = (
            claim_time - timedelta(seconds=max(1, int(lease_seconds)))
        ).isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_operation_outbox
                SET status = 'sending',
                    attempts = attempts + 1,
                    updated_at = ?
                WHERE outbox_id = ?
                  AND (
                    status IN ('pending', 'failed')
                    OR (status = 'sending' AND updated_at <= ?)
                  )
                """,
                (now_iso, str(outbox_id), lease_cutoff),
            )
            if cursor.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM inbound_operation_outbox WHERE outbox_id = ? LIMIT 1",
                (str(outbox_id),),
            ).fetchone()
        return _row_to_outbox(row)

    def complete_outbox(
        self, outbox_id: str, *, claim_attempts: int, receipt: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Settle one claimed generation and its operation receipt atomically."""
        self._ensure_schema()
        now = utc_now_iso()
        delivery_status = "sent" if bool(receipt.get("ok")) else "failed"
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM inbound_operation_outbox WHERE outbox_id = ? LIMIT 1",
                (str(outbox_id),),
            ).fetchone()
            outbox = _row_to_outbox(row)
            if outbox is None:
                return None
            cursor = conn.execute(
                """
                UPDATE inbound_operation_outbox
                SET status = ?,
                    receipt_json = ?,
                    updated_at = ?,
                    sent_at = CASE WHEN ? = 'sent' THEN ? ELSE sent_at END
                WHERE outbox_id = ?
                  AND status = 'sending'
                  AND attempts = ?
                """,
                (
                    delivery_status,
                    _json(receipt),
                    now,
                    delivery_status,
                    now,
                    str(outbox_id),
                    claim_attempts,
                ),
            )
            if cursor.rowcount != 1:
                return None
            operation_row = conn.execute(
                "SELECT result_json FROM inbound_pending_operations WHERE operation_id = ? LIMIT 1",
                (str(outbox["operation_id"]),),
            ).fetchone()
            operation_result = _loads(operation_row["result_json"]) if operation_row is not None else {}
            operation_result["final_receipt"] = {
                **receipt,
                "outbox_id": str(outbox_id),
                "outbox_status": delivery_status,
            }
            conn.execute(
                "UPDATE inbound_pending_operations SET result_json = ? WHERE operation_id = ?",
                (_json(operation_result), str(outbox["operation_id"])),
            )
        return self.get_outbox(outbox_id)

    def _set_status(
        self,
        operation_id: str,
        status: str,
        *,
        confirmed_at: str | None = None,
        applied_at: str | None = None,
        cancelled_at: str | None = None,
        result_json: str | None = None,
        expected_statuses: tuple[str, ...] | None = None,
        expected_payload_hash: str | None = None,
    ) -> bool:
        self._ensure_schema()
        status_clause = (" AND status IN (" + ",".join("?" for _ in expected_statuses) + ")") if expected_statuses else ""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE inbound_pending_operations
                SET status = ?,
                    confirmed_at = COALESCE(?, confirmed_at),
                    applied_at = COALESCE(?, applied_at),
                    cancelled_at = COALESCE(?, cancelled_at),
                    result_json = COALESCE(?, result_json)
                WHERE operation_id = ?
                  AND (? IS NULL OR payload_hash = ?)
                """ + status_clause,
                (
                    str(status),
                    confirmed_at,
                    applied_at,
                    cancelled_at,
                    result_json,
                    str(operation_id),
                    expected_payload_hash, expected_payload_hash,
                    *(expected_statuses or ()),
                ),
            )
            return cursor.rowcount == 1

    def _connect(self) -> sqlite3.Connection:
        conn = connect_inbound_sqlite(self.path, deadline_monotonic=self.deadline_monotonic)
        conn.row_factory = sqlite3.Row
        return conn

    def _list_operations(
        self,
        *,
        channel: str | None,
        sender_id: str | None,
        conversation_id: str | None,
        operation_types: set[str],
        statuses: set[str],
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        self._ensure_schema()
        normalized_channel = str(channel or "").strip().lower()
        normalized_sender = str(sender_id or "").strip()
        normalized_conversation = str(conversation_id or "").strip()
        normalized_statuses = {str(item).strip() for item in statuses if str(item).strip()} or {"previewed"}
        limit_value = max(1, min(int(limit or 100), 500))
        where = [f"status IN ({','.join('?' for _ in normalized_statuses)})"]
        params: list[Any] = sorted(normalized_statuses)
        if normalized_channel:
            where.append("channel = ?")
            params.append(normalized_channel)
        if normalized_sender:
            where.append("sender_id = ?")
            params.append(normalized_sender)
        if normalized_conversation and normalized_sender:
            where.append("(conversation_id = ? OR (conversation_id IS NULL OR conversation_id = ''))")
            params.append(normalized_conversation)
        elif normalized_conversation:
            where.append("conversation_id = ?")
            params.append(normalized_conversation)
        if operation_types:
            where.append("operation_type IN (" + ",".join("?" for _ in operation_types) + ")")
            params.extend(sorted(operation_types))
        if normalized_sender:
            where.append("(operation_type != 'trade_attribution' OR (conversation_id = ? AND conversation_id != ''))")
            params.append(normalized_conversation)
        params.append(limit_value)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM inbound_pending_operations
                WHERE {' AND '.join(where)}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            operation = _row_to_operation(row)
            if operation is None:
                continue
            out.append(operation)
        return out

    def _ensure_schema(self) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS inbound_pending_operations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        operation_id TEXT NOT NULL UNIQUE,
                        command_id TEXT NOT NULL,
                        channel TEXT NOT NULL,
                        sender_id TEXT NOT NULL,
                        conversation_id TEXT,
                        operation_type TEXT NOT NULL,
                        status TEXT NOT NULL,
                        payload_hash TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        preview_json TEXT NOT NULL,
                        signature_version TEXT,
                        signature TEXT,
                        result_json TEXT,
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        confirmed_at TEXT,
                        applied_at TEXT,
                        cancelled_at TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS inbound_operation_outbox (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        outbox_id TEXT NOT NULL UNIQUE,
                        operation_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        status TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        receipt_json TEXT,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        sent_at TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_inbound_operation_outbox_pending
                    ON inbound_operation_outbox(status, updated_at)
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_inbound_operations_status
                    ON inbound_pending_operations(status, expires_at)
                    """
                )
                _ensure_column(conn, "conversation_id", "TEXT")
                _ensure_column(conn, "signature_version", "TEXT")
                _ensure_column(conn, "signature", "TEXT")
        except sqlite3.Error as exc:
            raise inbound_sqlite_error(self.path, exc) from exc


def operation_is_expired(operation: dict[str, Any], *, now: datetime | None = None) -> bool:
    raw_expires_at = str(operation.get("expires_at") or "").strip()
    if not raw_expires_at:
        return True
    try:
        expires_at = datetime.fromisoformat(raw_expires_at)
    except Exception:
        return True
    effective_now = now or datetime.now(timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return effective_now >= expires_at


def _operation_is_stale_active(
    operation: dict[str, Any],
    *,
    now: datetime,
    confirmed_timeout_seconds: int,
    running_timeout_seconds: int,
) -> bool:
    status = str(operation.get("status") or "").strip()
    if status not in {"confirmed", "running"}:
        return False
    timeout_seconds = running_timeout_seconds if status == "running" else confirmed_timeout_seconds
    if timeout_seconds <= 0:
        return False
    anchor = _operation_active_anchor(operation)
    if anchor is not None and (now - anchor).total_seconds() < timeout_seconds:
        return False
    # Upgrade steps have individual budgets, not a one-hour total limit. The
    # worker records its local PID before applying; age alone cannot reap it.
    return not (status == "running" and _upgrade_worker_is_running(operation))


def _upgrade_worker_is_running(operation: dict[str, Any]) -> bool:
    if operation.get("operation_type") != "upgrade_now":
        return False
    result = operation.get("result") or {}
    pid = result.get("worker_pid")
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _operation_active_anchor(operation: dict[str, Any]) -> datetime | None:
    for key in ("confirmed_at", "created_at", "expires_at"):
        value = _parse_iso_datetime(operation.get(key))
        if value is not None:
            return value
    return None


def _parse_iso_datetime(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except Exception:
        return None
    return _as_utc(parsed)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _validate_pending_operation(
    operation: dict[str, Any],
    *,
    channel: str,
    sender_id: str,
    conversation_id: str | None,
    operation_types: set[str],
    allow_expired: bool,
    now: datetime | None,
    recoverable_statuses: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    stored_conversation = str(operation.get("conversation_id") or "").strip()
    normalized_conversation = str(conversation_id or "").strip()
    if operation.get("operation_type") == "trade_attribution" and (
        not normalized_conversation or stored_conversation != normalized_conversation
    ):
        return {"status": "forbidden"}
    if stored_conversation and normalized_conversation and stored_conversation != normalized_conversation:
        return {"status": "forbidden"}
    if str(operation.get("channel") or "") != (str(channel or "").strip().lower() or "local") or str(operation.get("sender_id") or "") != str(sender_id or "").strip():
        return {"status": "forbidden"}
    operation_type = str(operation.get("operation_type") or "")
    if operation_types and operation_type not in operation_types:
        return {"status": "wrong_family"}
    status = str(operation.get("status") or "").strip()
    if status in recoverable_statuses:
        return {"status": "resolved"}
    if status == "expired":
        return {"status": "resolved" if allow_expired else "expired"}
    if status != "previewed":
        return {"status": "invalid_status"}
    if not allow_expired and operation_is_expired(operation, now=now):
        return {"status": "expired"}
    return {"status": "resolved"}


def _operation_summary(operation: dict[str, Any]) -> dict[str, Any]:
    operation_type = str(operation.get("operation_type") or "")
    return {
        "operation_id": operation.get("operation_id"),
        "command_id": operation.get("command_id"),
        "operation_type": operation_type,
        "summary": _operation_summary_text(operation_type, operation),
        "conversation_id": operation.get("conversation_id"),
        "created_at": operation.get("created_at"),
        "expires_at": operation.get("expires_at"),
    }


def operation_summary(operation: dict[str, Any]) -> dict[str, Any]:
    return _operation_summary(operation)


def _operation_summary_text(operation_type: str, operation: dict[str, Any]) -> str:
    payload = operation.get("payload")
    payload_map = payload if isinstance(payload, dict) else {}
    args_raw = payload_map.get("arguments")
    args = args_raw if isinstance(args_raw, dict) else {}
    if operation_type == "trade_attribution":
        preview = operation.get("preview") or {}
        targets = preview.get("targets") or {}
        return str(payload_map.get("account")) + " " + "；".join(
            f"{fact['contract_key']['underlying_symbol']} {_option_contract_text(fact['contract_key'])} → {targets.get(fact['lot_id'], '待核实')}"
            for fact in preview.get("members") or [])
    if operation_type == "manual_open":
        return _manual_open_summary(args)
    if operation_type == "manual_close":
        return _manual_close_summary(args)
    if operation_type == "manual_expiry":
        return _manual_expiry_summary(args)
    if operation_type.startswith("symbol_"):
        return _symbol_operation_summary(operation_type, args, operation)
    if operation_type == "upgrade_now":
        return _upgrade_operation_summary(operation)
    if operation_type == "model_use":
        return _model_operation_summary(args, operation)
    if operation_type == "monitor_run_now":
        return _monitor_run_operation_summary(args, operation)
    return operation_type or "-"


def _manual_open_summary(args: dict[str, Any]) -> str:
    return " ".join(
        part
        for part in (
            str(args.get("account") or "-"),
            str(args.get("symbol") or "-"),
            _option_contract_text(args),
            f"{args.get('side') or '-'} {args.get('option_type') or '-'}",
            f"{args.get('contracts') or '-'}张",
            f"premium {args.get('premium_per_share') if args.get('premium_per_share') is not None else '-'}",
        )
        if part
    )


def _manual_close_summary(args: dict[str, Any]) -> str:
    lot_id = str(args.get("record_id") or "").strip()
    base = f"record_id {lot_id}" if lot_id else " ".join(
        part
        for part in (
            str(args.get("account") or "-"),
            str(args.get("symbol") or "-"),
            _option_contract_text(args),
            f"{args.get('side') or args.get('position_side') or '-'} {args.get('option_type') or '-'}",
        )
        if part
    )
    return f"{base} close {args.get('contracts_to_close') or '-'}张 @ {args.get('close_price') if args.get('close_price') is not None else '-'}"


def _manual_expiry_summary(args: dict[str, Any]) -> str:
    return " ".join(
        (
            str(args.get("account") or "-"),
            str(args.get("symbol") or "-"),
            _option_contract_text(args),
            str(args.get("position_side") or "-"),
            f"{args.get('contracts_to_close') or '-'}张",
        )
    )


def _option_contract_text(args: dict[str, Any]) -> str:
    expiration = str(args.get("expiration_ymd") or "-")
    strike = args.get("strike")
    option_type = str(args.get("option_type") or "").lower()
    suffix = "P" if option_type == "put" else ("C" if option_type == "call" else "")
    strike_text = "-" if strike is None else str(strike)
    return f"{expiration} {strike_text}{suffix}"


def _symbol_operation_summary(operation_type: str, args: dict[str, Any], operation: dict[str, Any]) -> str:
    preview = operation.get("preview")
    preview_map = preview if isinstance(preview, dict) else {}
    summary = preview_map.get("summary")
    summary_map = summary if isinstance(summary, dict) else {}
    symbol = str(summary_map.get("canonical_symbol") or args.get("symbol") or "-")
    if operation_type == "symbol_add":
        modes = []
        if args.get("sell_put_enabled"):
            modes.append("put")
        if args.get("sell_call_enabled"):
            modes.append("call")
        return f"add {symbol} {'/'.join(modes) if modes else '-'}"
    if operation_type == "symbol_edit":
        sets = args.get("set")
        fields = sorted(str(key) for key in sets) if isinstance(sets, dict) else []
        return f"edit {symbol} {','.join(fields) if fields else '-'}"
    if operation_type == "symbol_remove":
        return f"remove {symbol}"
    return f"{operation_type} {symbol}"


def _upgrade_operation_summary(operation: dict[str, Any]) -> str:
    preview = operation.get("preview")
    preview_map = preview if isinstance(preview, dict) else {}
    summary = preview_map.get("summary")
    summary_map = summary if isinstance(summary, dict) else {}
    current = str(summary_map.get("current_version") or "-")
    target = str(summary_map.get("target_version") or "-")
    status = str(summary_map.get("status") or "-")
    return f"{current} -> {target} status {status}"


def _model_operation_summary(args: dict[str, Any], operation: dict[str, Any]) -> str:
    preview = operation.get("preview")
    preview_map = preview if isinstance(preview, dict) else {}
    summary = preview_map.get("summary")
    summary_map = summary if isinstance(summary, dict) else {}
    source = str(summary_map.get("from") or "-")
    target = str(summary_map.get("to") or args.get("model_profile") or "-")
    return f"{source} -> {target}"


def _monitor_run_operation_summary(args: dict[str, Any], operation: dict[str, Any]) -> str:
    preview = operation.get("preview")
    preview_map = preview if isinstance(preview, dict) else {}
    summary = preview_map.get("summary")
    summary_map = summary if isinstance(summary, dict) else {}
    market = str(summary_map.get("market") or args.get("market") or "-")
    accounts_raw = summary_map.get("accounts") or args.get("accounts") or []
    accounts = [str(item) for item in accounts_raw] if isinstance(accounts_raw, list) else []
    timeout_seconds = summary_map.get("timeout_seconds") or args.get("timeout_seconds") or "-"
    return f"{market} tick-cron accounts {','.join(accounts) if accounts else '-'} timeout {timeout_seconds}"


def _json(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, sort_keys=True)


def _loads(value: Any) -> dict[str, Any]:
    try:
        decoded = json.loads(str(value or "{}"))
    except Exception:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _ensure_column(conn: sqlite3.Connection, name: str, column_type: str) -> None:
    rows = conn.execute("PRAGMA table_info(inbound_pending_operations)").fetchall()
    existing = {str(row[1]) for row in rows}
    if name not in existing:
        conn.execute(f"ALTER TABLE inbound_pending_operations ADD COLUMN {name} {column_type}")


def _row_to_operation(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = {key: row[key] for key in row.keys()}
    out["payload"] = _loads(out.get("payload_json"))
    out["preview"] = _loads(out.get("preview_json"))
    out["result"] = _loads(out.get("result_json"))
    return out


def _row_to_outbox(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = {key: row[key] for key in row.keys()}
    out["payload"] = _loads(out.get("payload_json"))
    out["receipt"] = _loads(out.get("receipt_json"))
    return out
