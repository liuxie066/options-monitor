"""Model-free SQLite schema initialization for BotHostStore and optional legacy memory tables."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import sqlite3
from typing import Any


REPLY_PAYLOAD_CLEANUP_CONDITION = "status IN ('delivered', 'terminal_failed', 'expired') AND payload_json != '{}'"
UNKNOWN_DELIVERY_TTL_SECONDS = 60 * 60
_MUTABLE_DELIVERY_PAYLOAD_KEYS = frozenset({"fallback_selected"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_MINIMAL_EXPIRY_AUTH_KEYS = (
    "channel",
    "sender_id",
    "conversation_id",
    "message_id",
    "scope",
    "transport_identity",
    "destination",
    "binding_generation",
)


def is_valid_payload_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.fullmatch(value))


def canonical_reply_payload_sha256(payload: dict[str, Any]) -> str:
    """Compute SHA-256 over immutable canonical business payload JSON (strict UTF-8, sorted keys, no NaN)."""
    if not isinstance(payload, dict):
        raise ValueError("reply payload must be a JSON object")
    immutable = {
        key: value
        for key, value in payload.items()
        if key not in _MUTABLE_DELIVERY_PAYLOAD_KEYS
    }
    encoded = json.dumps(
        immutable,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _reject_nonfinite(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def verify_reply_payload_integrity(payload_json: Any, payload_sha256: Any) -> dict[str, Any] | None:
    """Strictly parse a non-empty outbox JSON payload (no NaN/Infinity) and verify its canonical SHA-256."""
    if not is_valid_payload_sha256(payload_sha256):
        return None
    if not isinstance(payload_json, str):
        return None
    stripped = payload_json.strip()
    if not stripped or stripped == "{}":
        return None
    try:
        parsed = json.loads(stripped, parse_constant=_reject_nonfinite)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict) or not parsed:
        return None
    try:
        computed = canonical_reply_payload_sha256(parsed)
    except (ValueError, TypeError):
        return None
    if computed != payload_sha256:
        return None
    return parsed


def _parse_utc_datetime(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_unknown_delivery_expiry(created_at: Any, *, ttl_seconds: int = UNKNOWN_DELIVERY_TTL_SECONDS) -> str | None:
    created_dt = _parse_utc_datetime(created_at)
    if created_dt is None:
        return None
    capped_ttl = max(1, min(int(ttl_seconds), UNKNOWN_DELIVERY_TTL_SECONDS))
    return (created_dt + timedelta(seconds=capped_ttl)).isoformat()


def effective_reply_payload_expiry(
    *,
    created_at: Any,
    payload_expires_at: Any,
    status: str,
    reply_route: str,
) -> datetime | None:
    """Return the strict expiry deadline anchored at original created_at (never extended on update)."""
    if status != "delivery_unknown" and reply_route != "analysis":
        return _parse_utc_datetime(payload_expires_at)
    created_dt = _parse_utc_datetime(created_at)
    unknown_cap = (created_dt + timedelta(seconds=UNKNOWN_DELIVERY_TTL_SECONDS)) if created_dt is not None else None
    explicit_dt = _parse_utc_datetime(payload_expires_at)
    if explicit_dt is not None and unknown_cap is not None:
        return min(explicit_dt, unknown_cap)
    return explicit_dt or unknown_cap


def _minimal_expiry_authorization_json(raw_auth: Any) -> str | None:
    if not raw_auth:
        return None
    try:
        parsed = json.loads(str(raw_auth))
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    minimal = {key: parsed[key] for key in _MINIMAL_EXPIRY_AUTH_KEYS if key in parsed}
    return json.dumps(minimal, ensure_ascii=False, sort_keys=True) if minimal else None


def backfill_reply_payload_digests(conn: sqlite3.Connection) -> None:
    """Backfill payload_sha256 for legacy non-empty recoverable rows BEFORE terminal/expiry scrubbing.

    Already-scrubbed '{}' or corrupt rows keep payload_sha256=NULL so future duplicate enqueues
    fail closed with REPLY_PAYLOAD_CONFLICT instead of forging an empty-object digest.
    """
    rows = conn.execute(
        """
        SELECT delivery_key, payload_json, status, created_at, payload_sha256, payload_expires_at
        FROM bot_reply_outbox
        WHERE payload_sha256 IS NULL
           OR (status = 'delivery_unknown' AND payload_expires_at IS NULL)
        """
    ).fetchall()
    for row in rows:
        delivery_key, payload_json, status, created_at, existing_sha, existing_exp = (
            row[0], row[1], row[2], row[3], row[4], row[5],
        )
        new_sha = existing_sha
        if existing_sha is None and isinstance(payload_json, str):
            stripped = payload_json.strip()
            if stripped and stripped != "{}":
                try:
                    parsed = json.loads(stripped, parse_constant=_reject_nonfinite)
                    if isinstance(parsed, dict) and parsed:
                        new_sha = canonical_reply_payload_sha256(parsed)
                except (ValueError, TypeError):
                    new_sha = None
        new_exp = existing_exp
        if status == "delivery_unknown" and existing_exp is None:
            new_exp = compute_unknown_delivery_expiry(created_at)
        if new_sha != existing_sha or new_exp != existing_exp:
            conn.execute(
                """
                UPDATE bot_reply_outbox
                SET payload_sha256 = ?, payload_expires_at = ?
                WHERE delivery_key = ?
                """,
                (new_sha, new_exp, delivery_key),
            )


def has_expired_reply_payloads(conn: sqlite3.Connection, *, now_iso: str | None = None) -> bool:
    """Check whether any unknown-delivery or analysis outbox row has passed its payload TTL."""
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_reply_outbox)")}
    has_exp = "payload_expires_at" in columns
    has_route = "reply_route" in columns
    exp_col = "payload_expires_at" if has_exp else "NULL"
    route_col = "reply_route" if has_route else "'deterministic'"
    where_clause = (
        "payload_json != '{}' AND (status = 'delivery_unknown' OR reply_route = 'analysis')"
        if has_route
        else "payload_json != '{}' AND status = 'delivery_unknown'"
    )
    rows = conn.execute(
        f"SELECT status, created_at, {exp_col}, {route_col} FROM bot_reply_outbox WHERE {where_clause}"
    ).fetchall()
    if not rows:
        return False
    now_dt = _parse_utc_datetime(now_iso) or datetime.now(timezone.utc)
    for row in rows:
        status, created_at, payload_expires_at, reply_route = str(row[0] or ""), row[1], row[2], str(row[3] or "deterministic")
        expiry_dt = effective_reply_payload_expiry(
            created_at=created_at,
            payload_expires_at=payload_expires_at,
            status=status,
            reply_route=reply_route,
        )
        if expiry_dt is None or now_dt >= expiry_dt:
            return True
    return False


def scrub_terminal_replies(conn: sqlite3.Connection, *, now_iso: str | None = None) -> int:
    """Clear payload bodies for terminal rows and expired unknown/analysis rows while preserving payload_sha256."""
    scrubbed = 0
    cursor = conn.execute(
        f"""
        UPDATE bot_reply_outbox
        SET payload_json = '{{}}',
            last_error = CASE
                WHEN status = 'terminal_failed' THEN COALESCE(last_error, 'terminal_delivery_error')
                ELSE NULL
            END
        WHERE {REPLY_PAYLOAD_CLEANUP_CONDITION}
        """
    )
    scrubbed += int(cursor.rowcount or 0)

    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_reply_outbox)")}
    if "payload_expires_at" not in columns or "reply_route" not in columns:
        return scrubbed

    now_dt = _parse_utc_datetime(now_iso) or datetime.now(timezone.utc)
    now_text = now_dt.isoformat()
    rows = conn.execute(
        """
        SELECT delivery_key, channel, status, created_at, payload_expires_at, reply_route, authorization_json, last_error
        FROM bot_reply_outbox
        WHERE payload_json != '{}'
          AND (status = 'delivery_unknown' OR reply_route = 'analysis' OR payload_expires_at IS NOT NULL)
        """
    ).fetchall()
    for row in rows:
        delivery_key, channel, status, created_at, payload_expires_at, reply_route, auth_json, last_error = (
            row[0], str(row[1] or ""), str(row[2] or ""), row[3], row[4], str(row[5] or "deterministic"), row[6], row[7],
        )
        expiry_dt = effective_reply_payload_expiry(
            created_at=created_at,
            payload_expires_at=payload_expires_at,
            status=status,
            reply_route=reply_route,
        )
        if expiry_dt is None:
            if status != "delivery_unknown" and reply_route != "analysis":
                continue
        elif now_dt < expiry_dt:
            continue

        # Unknown stays delivery_unknown (never rewritten as delivered or expired).
        # An initiated delivering row that lost its lease and crossed TTL simultaneously MUST freeze as delivery_unknown.
        is_unknown_state = (
            status == "delivery_unknown"
            or str(last_error or "") == "delivery_outcome_unknown"
            or (status == "delivering" and (reply_route == "analysis" or channel == "feishu"))
        )
        next_status = "delivery_unknown" if is_unknown_state else "expired"
        next_error = (
            "delivery_outcome_unknown"
            if is_unknown_state
            else (str(last_error or "").strip() or "reply_payload_expired")
        )
        minimal_auth = _minimal_expiry_authorization_json(auth_json)
        updated = conn.execute(
            """
            UPDATE bot_reply_outbox
            SET status = ?,
                payload_json = '{}',
                receipt_json = '{}',
                authorization_json = ?,
                last_error = ?,
                updated_at = ?
            WHERE delivery_key = ?
            """,
            (next_status, minimal_auth, next_error, now_text, delivery_key),
        )
        scrubbed += int(updated.rowcount or 0)
    return scrubbed


def ensure_host_schema(conn: sqlite3.Connection) -> None:
    """Create and migrate BotHostStore tables (including bot_reply_outbox) without loading bot.memory or model_config."""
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
            payload_sha256 TEXT,
            payload_expires_at TEXT,
            reply_route TEXT NOT NULL DEFAULT 'deterministic',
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
        conn.commit()
    reply_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_reply_outbox)")}
    if any(col not in reply_columns for col in ("payload_sha256", "payload_expires_at", "reply_route")):
        conn.execute("BEGIN IMMEDIATE")
        reply_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bot_reply_outbox)")}
        if "payload_sha256" not in reply_columns:
            conn.execute("ALTER TABLE bot_reply_outbox ADD COLUMN payload_sha256 TEXT")
        if "payload_expires_at" not in reply_columns:
            conn.execute("ALTER TABLE bot_reply_outbox ADD COLUMN payload_expires_at TEXT")
        if "reply_route" not in reply_columns:
            conn.execute("ALTER TABLE bot_reply_outbox ADD COLUMN reply_route TEXT NOT NULL DEFAULT 'deterministic'")
        conn.commit()

    for column, definition in (("lease_id", "TEXT"), ("deadline_at", "TEXT"), ("progress_json", "TEXT NOT NULL DEFAULT '{}'")):
        if column not in run_columns:
            conn.execute(f"ALTER TABLE bot_runs ADD COLUMN {column} {definition}")
    conn.execute("CREATE INDEX IF NOT EXISTS bot_runs_progress_owner ON bot_runs(json_extract(progress_json, '$.owner_scope'), started_at)")
    if "contract_json" not in run_columns:
        conn.execute("ALTER TABLE bot_runs ADD COLUMN contract_json TEXT NOT NULL DEFAULT '{}'")
    if "resumed_from" not in run_columns:
        conn.execute("ALTER TABLE bot_runs ADD COLUMN resumed_from TEXT")
    if "resume_attempts" not in run_columns:
        conn.execute("ALTER TABLE bot_runs ADD COLUMN resume_attempts INTEGER NOT NULL DEFAULT 0")
    if "termination_reason" not in run_columns:
        conn.execute("ALTER TABLE bot_runs ADD COLUMN termination_reason TEXT")
    # CRITICAL ORDER: backfill recoverable legacy digests BEFORE scrubbing terminal/expired rows.
    backfill_reply_payload_digests(conn)
    scrub_terminal_replies(conn)
    if "metrics_json" not in run_columns:
        conn.execute("ALTER TABLE bot_runs ADD COLUMN metrics_json TEXT NOT NULL DEFAULT '{}'")
    if "admission_state" not in run_columns:
        conn.execute(
            "ALTER TABLE bot_runs ADD COLUMN admission_state TEXT NOT NULL DEFAULT 'open'"
        )


def ensure_memory_schema(conn: sqlite3.Connection) -> None:
    """Legacy Bot memory tables, initialized only when legacy BotMemoryStore is used."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bot_memory (
            id TEXT PRIMARY KEY, owner_scope TEXT NOT NULL, account_scope TEXT,
            kind TEXT NOT NULL, content TEXT NOT NULL, source_refs_json TEXT NOT NULL,
            superseded_source_refs_json TEXT NOT NULL DEFAULT '[]', source_time TEXT NOT NULL,
            revision INTEGER NOT NULL, state TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS bot_memory_scope ON bot_memory(owner_scope, state, account_scope, kind, updated_at);
        CREATE TABLE IF NOT EXISTS bot_memory_jobs (
            run_id TEXT PRIMARY KEY, owner_scope TEXT NOT NULL, source_refs_json TEXT NOT NULL,
            memory_epoch INTEGER NOT NULL, lease_id TEXT, lease_until REAL,
            attempt INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'pending',
            cost_json TEXT NOT NULL DEFAULT '{}', last_error TEXT, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS bot_memory_jobs_pending ON bot_memory_jobs(state, updated_at);
        """
    )


__all__ = [
    "REPLY_PAYLOAD_CLEANUP_CONDITION",
    "UNKNOWN_DELIVERY_TTL_SECONDS",
    "backfill_reply_payload_digests",
    "canonical_reply_payload_sha256",
    "compute_unknown_delivery_expiry",
    "effective_reply_payload_expiry",
    "ensure_host_schema",
    "ensure_memory_schema",
    "has_expired_reply_payloads",
    "is_valid_payload_sha256",
    "scrub_terminal_replies",
    "verify_reply_payload_integrity",
]
