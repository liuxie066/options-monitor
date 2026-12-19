"""Model-free SQLite schema initialization for BotHostStore and optional legacy memory tables."""
from __future__ import annotations

import sqlite3


REPLY_PAYLOAD_CLEANUP_CONDITION = "status IN ('delivered', 'terminal_failed', 'expired') AND payload_json != '{}'"


def scrub_terminal_replies(conn: sqlite3.Connection) -> None:
    conn.execute(
        f"""
        UPDATE bot_reply_outbox
        SET payload_json = '{{}}', last_error = NULL
        WHERE {REPLY_PAYLOAD_CLEANUP_CONDITION}
        """
    )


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
    if "contract_json" not in run_columns:
        conn.execute("ALTER TABLE bot_runs ADD COLUMN contract_json TEXT NOT NULL DEFAULT '{}'")
    if "resumed_from" not in run_columns:
        conn.execute("ALTER TABLE bot_runs ADD COLUMN resumed_from TEXT")
    if "resume_attempts" not in run_columns:
        conn.execute("ALTER TABLE bot_runs ADD COLUMN resume_attempts INTEGER NOT NULL DEFAULT 0")
    if "termination_reason" not in run_columns:
        conn.execute("ALTER TABLE bot_runs ADD COLUMN termination_reason TEXT")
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
    "ensure_host_schema",
    "ensure_memory_schema",
    "scrub_terminal_replies",
]
