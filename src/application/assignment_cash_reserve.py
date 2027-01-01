"""Application service & SQLite store for Short Put assignment debit-confirmation reserves.

- Independent SQLite store at <runtime_root>/output_shared/state/assignment_cash_reserves.sqlite3.
- Read-only queries use ?mode=ro and never create or modify the database file.
- Coherent single-transaction ledger watermark reads prevent stale overwrites while allowing
  in-place fee backfill updates (which bump position_projection_source_state.source_generation).
- Atomic BEGIN IMMEDIATE transactions coordinate reserve state changes with notification card
  version invalidation and PATCH queueing.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from domain.domain.assignment_cash_reserve import (
    DEFAULT_BOOTSTRAP_RECENT_DAYS,
    DEFAULT_BOOTSTRAP_SETTLEMENT_DAYS,
    assignment_reserve_summary,
    confirm_records,
    extract_short_put_assignment_facts,
    reconcile_assignment_reserves,
    recover_conflict_records,
    restore_historical_exempt_records,
    undo_confirmations,
)
from domain.domain.assignment_cash_notification import desired_card_state_for_events
from src.application.runtime_paths import resolve_runtime_root
from src.application.scheduled_market_calendar import scheduled_market_day_status
from src.infrastructure.private_storage import connect_private_sqlite


DEFAULT_PREVIEW_TTL_SEC = 600


def database_path(runtime_root: str | Path | None = None) -> Path:
    root = (
        Path(runtime_root).resolve()
        if runtime_root is not None
        else resolve_runtime_root(repo_root=Path(__file__).resolve().parents[2]).runtime_root
    )
    return root / "output_shared" / "state" / "assignment_cash_reserves.sqlite3"


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assignment_reserve_states (
            account TEXT PRIMARY KEY,
            payload TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assignment_notification_cards (
            card_id TEXT PRIMARY KEY,
            account TEXT NOT NULL,
            currency TEXT NOT NULL,
            route_key TEXT NOT NULL,
            provider_message_id TEXT,
            card_version INTEGER NOT NULL,
            bound_event_ids_json TEXT NOT NULL,
            card_state TEXT NOT NULL,
            last_rendered_fingerprint TEXT,
            desired_rendered_fingerprint TEXT NOT NULL,
            patch_attempt_count INTEGER NOT NULL DEFAULT 0,
            next_patch_at_ms INTEGER,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assignment_notification_deliveries (
            delivery_id TEXT PRIMARY KEY,
            idempotency_key TEXT NOT NULL UNIQUE,
            group_key TEXT NOT NULL,
            account TEXT NOT NULL,
            currency TEXT NOT NULL,
            route_key TEXT NOT NULL,
            trigger_kind TEXT NOT NULL,
            week_bucket TEXT,
            target_event_ids_json TEXT NOT NULL,
            trigger_event_ids_json TEXT,
            sent_records_snapshot_json TEXT,
            sent_rendered_fingerprint TEXT,
            claim_token TEXT,
            batch_state_fingerprint TEXT NOT NULL,
            card_id TEXT,
            status TEXT NOT NULL,
            provider_message_id TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            lease_expired INTEGER NOT NULL DEFAULT 0,
            next_attempt_at_ms INTEGER,
            last_error TEXT,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    existing_cols = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(assignment_notification_deliveries)").fetchall()
    }
    if "trigger_event_ids_json" not in existing_cols:
        conn.execute(
            "ALTER TABLE assignment_notification_deliveries ADD COLUMN trigger_event_ids_json TEXT"
        )
    if "sent_records_snapshot_json" not in existing_cols:
        conn.execute(
            "ALTER TABLE assignment_notification_deliveries ADD COLUMN sent_records_snapshot_json TEXT"
        )
    if "sent_rendered_fingerprint" not in existing_cols:
        conn.execute(
            "ALTER TABLE assignment_notification_deliveries ADD COLUMN sent_rendered_fingerprint TEXT"
        )
    if "claim_token" not in existing_cols:
        conn.execute(
            "ALTER TABLE assignment_notification_deliveries ADD COLUMN claim_token TEXT"
        )
    if "lease_expired" not in existing_cols:
        conn.execute(
            "ALTER TABLE assignment_notification_deliveries ADD COLUMN lease_expired INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assignment_notification_markers (
            account TEXT NOT NULL,
            assignment_event_id TEXT NOT NULL,
            notified_at_ms INTEGER,
            last_notified_evidence_fingerprint TEXT,
            last_notified_status TEXT,
            overdue_notified_at_ms INTEGER,
            last_weekly_bucket TEXT,
            last_weekly_summary_at_ms INTEGER,
            last_reminded_at_ms INTEGER,
            updated_at_ms INTEGER NOT NULL,
            PRIMARY KEY (account, assignment_event_id)
        )
        """
    )
    marker_cols = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(assignment_notification_markers)").fetchall()
    }
    if "last_reminded_at_ms" not in marker_cols:
        conn.execute(
            "ALTER TABLE assignment_notification_markers ADD COLUMN last_reminded_at_ms INTEGER"
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS assignment_action_previews (
            preview_id TEXT PRIMARY KEY,
            account TEXT NOT NULL,
            binding TEXT NOT NULL,
            action TEXT NOT NULL,
            channel TEXT NOT NULL,
            sender_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            targets_json TEXT NOT NULL,
            expires_at_ms INTEGER NOT NULL,
            consumed_operation_id TEXT,
            created_at_ms INTEGER NOT NULL
        )
        """
    )


@contextmanager
def transaction(path: str | Path, *, persist: bool = True):
    target = Path(path).resolve()
    if not persist:
        if not target.exists():
            yield None
            return
        conn = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            yield conn
        finally:
            conn.close()
        return

    conn = connect_private_sqlite(target, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _now_ms(now_ms: int | None = None) -> int:
    if now_ms is not None:
        return int(now_ms)
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _is_missing_table_error(exc: sqlite3.OperationalError) -> bool:
    return "no such table" in str(exc).lower()


def read_state(conn: sqlite3.Connection | None, account: str) -> dict[str, Any] | None:
    if conn is None:
        return None
    account_norm = str(account or "").strip().lower()
    try:
        row = conn.execute(
            "SELECT payload FROM assignment_reserve_states WHERE account = ?",
            (account_norm,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if _is_missing_table_error(exc):
            return None
        raise
    return json.loads(row[0]) if row else None


def read_card_row(conn: sqlite3.Connection | None, card_id: str) -> dict[str, Any] | None:
    if conn is None:
        return None
    cid = str(card_id or "").strip()
    if not cid:
        return None
    try:
        row = conn.execute(
            "SELECT * FROM assignment_notification_cards WHERE card_id = ?",
            (cid,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if _is_missing_table_error(exc):
            return None
        raise
    return dict(row) if row is not None else None


def save_state(conn: sqlite3.Connection, account: str, state: Mapping[str, Any]) -> None:
    account_norm = str(account or "").strip().lower()
    conn.execute(
        """
        INSERT INTO assignment_reserve_states (account, payload)
        VALUES (?, ?)
        ON CONFLICT(account) DO UPDATE SET payload = excluded.payload
        """,
        (account_norm, json.dumps(state, ensure_ascii=False, sort_keys=True)),
    )


def _mark_affected_cards_for_patch(
    conn: sqlite3.Connection,
    *,
    account: str,
    records: Mapping[str, Mapping[str, Any]],
    affected_event_ids: Sequence[str],
    now_ms: int,
) -> list[str]:
    """Inside an active BEGIN IMMEDIATE tx, invalidate card buttons & enqueue PATCH."""
    affected_set = {str(eid).strip() for eid in affected_event_ids if str(eid).strip()}
    if not affected_set:
        return []
    rows = conn.execute(
        """
        SELECT card_id, currency, provider_message_id, card_version,
               bound_event_ids_json, card_state, desired_rendered_fingerprint
        FROM assignment_notification_cards
        WHERE account = ?
        """,
        (str(account or "").strip().lower(),),
    ).fetchall()
    queued_card_ids: list[str] = []
    for row in rows:
        bound_ids = json.loads(row["bound_event_ids_json"])
        if not (affected_set & set(bound_ids)):
            continue
        desired = desired_card_state_for_events(
            account=account,
            currency=row["currency"],
            bound_event_ids=bound_ids,
            records=records,
        )
        new_version = int(row["card_version"]) + 1
        has_msg = bool(str(row["provider_message_id"] or "").strip())
        cur_state = str(row["card_state"] or "")
        if cur_state == "route_revoked":
            # Never re-queue or PATCH a revoked recipient card; still bump card_version & desired fp.
            next_state = "route_revoked"
        elif has_msg:
            next_state = "patch_pending"
            queued_card_ids.append(str(row["card_id"]))
        elif cur_state == "sending":
            # In-flight send has no message_id yet; keep 'sending' and update desired_rendered_fingerprint
            # so when the delayed 'sent' receipt arrives, reconcile_send_receipt detects mismatch and queues PATCH!
            next_state = "sending"
        else:
            next_state = "completed" if desired["all_terminal"] else cur_state
        conn.execute(
            """
            UPDATE assignment_notification_cards
            SET card_version = ?,
                card_state = ?,
                desired_rendered_fingerprint = ?,
                next_patch_at_ms = CASE WHEN ? = 'patch_pending' THEN ? ELSE next_patch_at_ms END,
                updated_at_ms = ?
            WHERE card_id = ?
            """,
            (
                new_version,
                next_state,
                desired["rendered_fingerprint"],
                next_state,
                now_ms,
                now_ms,
                row["card_id"],
            ),
        )
    return queued_card_ids


def _validate_watermark_advance(
    stored: Mapping[str, Any] | None,
    new_watermark: Mapping[str, Any] | None,
    *,
    verify_live_watermark_fn: Callable[[], Mapping[str, Any]] | None = None,
) -> None:
    if not isinstance(stored, Mapping) or not isinstance(new_watermark, Mapping):
        return
    prev_wm = stored.get("ledger_watermark")
    if not isinstance(prev_wm, Mapping):
        return
    prev_sg = int(prev_wm.get("source_generation") or 0)
    new_sg = int(new_watermark.get("source_generation") or 0)
    prev_dg = int(prev_wm.get("decision_input_generation") or 0)
    new_dg = int(new_watermark.get("decision_input_generation") or 0)
    if new_sg < prev_sg or new_dg < prev_dg:
        raise ValueError(
            f"stale_ledger_observation: source_generation {new_sg}<{prev_sg} "
            f"or decision_input_generation {new_dg}<{prev_dg}"
        )
    if new_sg > prev_sg or new_dg > prev_dg:
        return
    # Both generations equal: check decision_state_fingerprint
    prev_fp = prev_wm.get("decision_state_fingerprint")
    new_fp = new_watermark.get("decision_state_fingerprint")
    if prev_fp and new_fp and prev_fp != new_fp:
        if verify_live_watermark_fn is None:
            raise ValueError("stale_ledger_observation: fingerprint_changed_without_generation_advance")
        live_wm = verify_live_watermark_fn()
        if (
            not isinstance(live_wm, Mapping)
            or live_wm.get("decision_state_fingerprint") != new_fp
            or int(live_wm.get("source_generation") or 0) != new_sg
            or int(live_wm.get("decision_input_generation") or 0) != new_dg
        ):
            raise ValueError("stale_ledger_observation: fingerprint_not_current_on_recheck")


_PERSISTED_ABSENT_FINGERPRINT = "__absent__"


def persisted_state_fingerprint_for_row(stored: Mapping[str, Any] | None) -> str:
    """Compute a deterministic fingerprint of the raw persisted reserve row (or '__absent__')."""
    if stored is None:
        return _PERSISTED_ABSENT_FINGERPRINT
    return str(assignment_reserve_summary(stored).get("state_fingerprint") or "")


def _card_visible_record_signature(rec: Any) -> dict[str, Any] | None:
    """Return only display/button-relevant fields of a reserve record.

    Excludes diagnostic read-health fields (e.g. last_evidence_fetch_error) and timestamps so
    transient broker fetch errors never bump card_version or invalidate active card buttons.
    """
    if not isinstance(rec, Mapping):
        return None
    proposed = rec.get("proposed_fact")
    proposed_reserved = proposed.get("reserved_amount") if isinstance(proposed, Mapping) else None
    return {
        "assignment_event_id": rec.get("assignment_event_id"),
        "symbol": rec.get("symbol"),
        "expiration_ymd": rec.get("expiration_ymd"),
        "strike": rec.get("strike"),
        "contracts": rec.get("contracts"),
        "currency": rec.get("currency"),
        "principal": rec.get("principal"),
        "known_fee": rec.get("known_fee"),
        "fee_status": rec.get("fee_status"),
        "reserved_amount": rec.get("reserved_amount"),
        "expected_settlement_date": rec.get("expected_settlement_date"),
        "status": rec.get("status"),
        "conflict_kind": rec.get("conflict_kind"),
        "ownership_exclusion_reason": rec.get("ownership_exclusion_reason"),
        "state_version": rec.get("state_version"),
        "financial_fact_fingerprint": rec.get("financial_fact_fingerprint"),
        "evidence_fingerprint": rec.get("evidence_fingerprint"),
        "proposed_reserved_amount": proposed_reserved,
    }


def observe_assignment_cash_reserves(
    *,
    account: str,
    binding: str,
    trade_events: Sequence[Mapping[str, Any]],
    ledger_watermark: Mapping[str, Any] | None = None,
    broker_evidence_by_event_id: Mapping[str, Mapping[str, Any]] | None = None,
    runtime_root: str | Path | None = None,
    path: str | Path | None = None,
    persist: bool = False,
    now_ms: int | None = None,
    recent_days: int = DEFAULT_BOOTSTRAP_RECENT_DAYS,
    settlement_recent_days: int = DEFAULT_BOOTSTRAP_SETTLEMENT_DAYS,
    verify_live_watermark_fn: Callable[[], Mapping[str, Any]] | None = None,
    market_day_status_fn: Callable[..., Mapping[str, Any]] | None = scheduled_market_day_status,
) -> dict[str, Any]:
    """Observe (read-only or persisted) Short Put assignment debit-confirmation reserves."""
    effective_ms = _now_ms(now_ms)
    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)

    if not persist:
        try:
            with transaction(db_file, persist=False) as conn:
                previous = read_state(conn, account)
            tracked_ids = set((previous.get("records") or {}).keys()) if isinstance(previous, Mapping) else set()
            facts = extract_short_put_assignment_facts(
                trade_events,
                account=account,
                binding=binding,
                tracked_event_ids=tracked_ids,
                market_day_status_fn=market_day_status_fn,
            )
            projected = reconcile_assignment_reserves(
                previous,
                facts,
                account=account,
                binding=binding,
                now_ms=effective_ms,
                broker_evidence_by_event_id=broker_evidence_by_event_id,
                ledger_watermark=ledger_watermark,
                persist=False,
                recent_days=recent_days,
                settlement_recent_days=settlement_recent_days,
            )
            summary = assignment_reserve_summary(projected)
            summary["persisted_state_fingerprint"] = persisted_state_fingerprint_for_row(previous)
            return summary
        except Exception as exc:
            return {
                "status": "unavailable",
                "reason": f"assignment_reserve_read_unavailable:{type(exc).__name__}",
                "account": str(account or "").strip().lower(),
                "binding": str(binding or "").strip(),
                "reserved_by_currency": {},
                "blocked_currencies": [],
            }

    try:
        with transaction(db_file, persist=True) as conn:
            previous = read_state(conn, account)
            _validate_watermark_advance(
                previous,
                ledger_watermark,
                verify_live_watermark_fn=verify_live_watermark_fn,
            )
            tracked_ids = set((previous.get("records") or {}).keys()) if isinstance(previous, Mapping) else set()
            facts = extract_short_put_assignment_facts(
                trade_events,
                account=account,
                binding=binding,
                tracked_event_ids=tracked_ids,
                market_day_status_fn=market_day_status_fn,
            )
            proposed = reconcile_assignment_reserves(
                previous,
                facts,
                account=account,
                binding=binding,
                now_ms=effective_ms,
                broker_evidence_by_event_id=broker_evidence_by_event_id,
                ledger_watermark=ledger_watermark,
                persist=True,
                recent_days=recent_days,
                settlement_recent_days=settlement_recent_days,
            )
            prev_records = (previous or {}).get("records") or {}
            changed_eids = [
                eid
                for eid, rec in proposed["records"].items()
                if _card_visible_record_signature(prev_records.get(eid))
                != _card_visible_record_signature(rec)
            ]
            save_state(conn, account, proposed)
            if changed_eids:
                _mark_affected_cards_for_patch(
                    conn,
                    account=account,
                    records=proposed["records"],
                    affected_event_ids=changed_eids,
                    now_ms=effective_ms,
                )
        summary = assignment_reserve_summary(proposed)
        summary["persisted_state_fingerprint"] = str(summary.get("state_fingerprint") or "")
        return summary
    except ValueError as exc:
        if "stale_ledger_observation" in str(exc):
            raise
        return {
            "status": "unavailable",
            "reason": f"assignment_reserve_storage_unavailable:{exc}",
            "account": str(account or "").strip().lower(),
            "binding": str(binding or "").strip(),
            "reserved_by_currency": {},
            "blocked_currencies": [],
        }
    except Exception as exc:
        return {
            "status": "unavailable",
            "reason": f"assignment_reserve_storage_unavailable:{type(exc).__name__}",
            "account": str(account or "").strip().lower(),
            "binding": str(binding or "").strip(),
            "reserved_by_currency": {},
            "blocked_currencies": [],
        }


def collect_readonly_assignment_evidence(
    *,
    gateway: Any,
    account_id: str,
    environment: str,
    clearing_dates: Sequence[str],
    controls: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only broker evidence collector with strict type & scope validation (never releases reserves)."""
    flows: list[dict[str, Any]] = []
    errors: list[str] = []
    expected_acc = str(account_id or "").strip()
    expected_env = str(environment or "").strip().upper()
    for day in sorted(set(str(d or "").strip() for d in clearing_dates if str(d or "").strip())):
        try:
            if hasattr(gateway, "fetch_daily_cash_flows"):
                rows = gateway.fetch_daily_cash_flows(
                    physical_account_id=expected_acc,
                    environment=expected_env,
                    clearing_date=day,
                    **dict(controls or {}),
                )
            else:
                rows = gateway.get_cash_flows(
                    acc_id=expected_acc,
                    trd_env=expected_env,
                    clearing_date=day,
                    **dict(controls or {}),
                )
            if hasattr(rows, "to_dict"):
                rows = rows.to_dict("records")
            if not isinstance(rows, list):
                errors.append(f"cash_flow_invalid_response:{day}:{type(rows).__name__}")
                continue
            for item in rows:
                if not isinstance(item, Mapping):
                    errors.append(f"cash_flow_invalid_row:{day}:{type(item).__name__}")
                    continue
                row = dict(item)
                row_accs = {
                    str(row.get(k) or "").strip()
                    for k in ("acc_id", "account_id", "futu_account_id")
                    if str(row.get(k) or "").strip()
                }
                if row_accs and (len(row_accs) > 1 or (expected_acc and any(a != expected_acc for a in row_accs))):
                    errors.append(f"cash_flow_scope_conflict:{day}:account_mismatch:{','.join(sorted(row_accs))}")
                    continue
                row_envs = {
                    str(row.get(k) or "").strip().upper()
                    for k in ("trd_env", "environment")
                    if str(row.get(k) or "").strip()
                }
                if row_envs and (len(row_envs) > 1 or (expected_env and any(e != expected_env for e in row_envs))):
                    errors.append(f"cash_flow_scope_conflict:{day}:trd_env_mismatch:{','.join(sorted(row_envs))}")
                    continue
                row_day = str(row.get("clearing_date") or "").strip()[:10]
                if row_day and row_day != day:
                    errors.append(f"cash_flow_scope_conflict:{day}:clearing_date_mismatch:{row_day}")
                    continue
                flows.append(row)
        except Exception as exc:
            errors.append(f"cash_flow_read_failed:{day}:{type(exc).__name__}")
    return {
        "read_only": True,
        "fetch_status": "ok" if not errors else "error",
        "cash_flow_count": len(flows),
        "cash_flows": flows,
        "errors": errors,
    }


def fence_or_read_operation_in_reserve_store(
    *,
    account: str,
    operation_id: str,
    preview_id: str | None = None,
    runtime_root: str | Path | None = None,
    path: str | Path | None = None,
    now_ms: int | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Atomically either return an already-committed receipt OR fence operation_id as aborted.

    Serialized on the same SQLite BEGIN IMMEDIATE lock as execute_action_preview and
    resolve_unknown_delivery so recovery and an in-flight executor can NEVER both succeed.
    """
    account_norm = str(account or "").strip().lower()
    op_key = str(operation_id or "").strip()
    if not account_norm or not op_key:
        raise ValueError("account and operation_id are required")
    effective_ms = _now_ms(now_ms)
    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)
    with transaction(db_file, persist=True) as conn:
        state = read_state(conn, account_norm)
        if state is None:
            return "aborted", None
        raw_op = (state.get("operations") or {}).get(op_key)
        if isinstance(raw_op, dict):
            inner = raw_op.get("receipt")
            return "committed", (dict(inner) if isinstance(inner, dict) else dict(raw_op))
        aborted = state.setdefault("aborted_operations", {})
        if op_key not in aborted:
            aborted[op_key] = {"aborted_at_ms": effective_ms, "reason": "recovery_fence_aborted"}
            save_state(conn, account_norm, state)
        if preview_id:
            conn.execute(
                """
                UPDATE assignment_action_previews
                SET consumed_operation_id = ?
                WHERE preview_id = ? AND consumed_operation_id IS NULL
                """,
                (f"aborted:{op_key}", str(preview_id).strip()),
            )
        return "aborted", None


def create_action_preview(
    *,
    account: str,
    binding: str,
    action: str,
    event_ids: Sequence[str],
    channel: str,
    sender_id: str,
    conversation_id: str,
    runtime_root: str | Path | None = None,
    path: str | Path | None = None,
    now_ms: int | None = None,
    ttl_sec: int = DEFAULT_PREVIEW_TTL_SEC,
) -> dict[str, Any]:
    """Create a timed server-side preview binding exact observed state_version/fingerprint/round."""
    action_norm = str(action or "").strip().lower()
    if action_norm not in {"confirm", "undo", "recover_to_pending", "restore_exempt"}:
        raise ValueError(f"unsupported assignment reserve action: {action_norm}")
    selected = list(dict.fromkeys(str(item or "").strip() for item in event_ids if str(item or "").strip()))
    if not selected:
        raise ValueError("at least one assignment_event_id is required")
    effective_ms = _now_ms(now_ms)
    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)

    with transaction(db_file, persist=True) as conn:
        state = read_state(conn, account)
        if state is None:
            raise ValueError("assignment_reserve_state_not_initialized")
        if state.get("binding") != binding:
            raise ValueError("assignment_reserve_binding_mismatch")
        records = state.get("records") or {}
        targets: list[dict[str, Any]] = []
        seen_conflict_kinds: set[str] = set()
        for eid in selected:
            rec = records.get(eid)
            if not isinstance(rec, Mapping):
                raise ValueError(f"assignment_record_not_found: {eid}")
            status = str(rec.get("status") or "")
            if action_norm == "confirm" and status != "pending":
                raise ValueError(f"assignment_record_not_pending: {eid}")
            if action_norm == "undo" and status != "confirmed":
                raise ValueError(f"assignment_record_not_confirmed: {eid}")
            if action_norm == "recover_to_pending":
                ckind = str(rec.get("conflict_kind") or "")
                if status != "conflict" or ckind not in {"post_confirm_fact_change", "ownership_reassigned"}:
                    raise ValueError(f"assignment_record_not_recoverable_conflict: {eid}")
                seen_conflict_kinds.add(ckind)
            if action_norm == "restore_exempt" and status != "historical_exempt":
                raise ValueError(f"assignment_record_not_historical_exempt: {eid}")
            proposed_fact = (
                rec.get("proposed_fact")
                if rec.get("conflict_kind") == "post_confirm_fact_change"
                and isinstance(rec.get("proposed_fact"), Mapping)
                else None
            )
            target_item: dict[str, Any] = {
                "assignment_event_id": eid,
                "symbol": rec.get("symbol"),
                "currency": rec.get("currency"),
                "reserved_amount": rec.get("reserved_amount"),
                "fee_status": rec.get("fee_status"),
                "known_fee": rec.get("known_fee"),
                "status": status,
                "conflict_kind": rec.get("conflict_kind"),
                "ownership_exclusion_reason": rec.get("ownership_exclusion_reason"),
                "state_version": int(rec.get("state_version") or 0),
                "evidence_fingerprint": str(rec.get("evidence_fingerprint") or ""),
                "confirmation_round_id": rec.get("confirmation_round_id"),
            }
            if proposed_fact is not None:
                target_item["proposed_currency"] = proposed_fact.get("currency")
                target_item["proposed_reserved_amount"] = proposed_fact.get("reserved_amount")
                target_item["proposed_fee_status"] = proposed_fact.get("fee_status")
                target_item["proposed_known_fee"] = proposed_fact.get("known_fee")
            targets.append(target_item)
        if action_norm == "recover_to_pending" and len(seen_conflict_kinds) > 1:
            raise ValueError("assignment_conflict_mixed_kinds_not_allowed")
        preview_id = f"asgn_prev_{uuid4().hex[:16]}"
        expires_at_ms = effective_ms + max(1, int(ttl_sec)) * 1000
        conn.execute(
            """
            INSERT INTO assignment_action_previews (
                preview_id, account, binding, action, channel, sender_id,
                conversation_id, targets_json, expires_at_ms, consumed_operation_id, created_at_ms
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                preview_id,
                str(account).strip().lower(),
                str(binding).strip(),
                action_norm,
                str(channel).strip(),
                str(sender_id).strip(),
                str(conversation_id).strip(),
                json.dumps(targets, ensure_ascii=False, sort_keys=True),
                expires_at_ms,
                effective_ms,
            ),
        )
    return {
        "preview_id": preview_id,
        "account": str(account).strip().lower(),
        "binding": str(binding).strip(),
        "action": action_norm,
        "targets": targets,
        "expires_at_ms": expires_at_ms,
        "created_at_ms": effective_ms,
    }


def _apply_domain_action(
    state: Mapping[str, Any],
    *,
    action: str,
    event_ids: Sequence[str],
    expected_versions: Mapping[str, int],
    expected_evidence_fingerprints: Mapping[str, str],
    expected_rounds: Mapping[str, str],
    actor: str,
    operation_id: str,
    now_ms: int,
    note: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    if action == "confirm":
        return confirm_records(
            state,
            event_ids=event_ids,
            expected_versions=expected_versions,
            expected_evidence_fingerprints=expected_evidence_fingerprints,
            actor=actor,
            operation_id=operation_id,
            now_ms=now_ms,
            note=note,
        )
    if action == "undo":
        return undo_confirmations(
            state,
            event_ids=event_ids,
            expected_versions=expected_versions,
            expected_rounds=expected_rounds,
            actor=actor,
            operation_id=operation_id,
            now_ms=now_ms,
            reason=note,
        )
    if action == "recover_to_pending":
        return recover_conflict_records(
            state,
            event_ids=event_ids,
            expected_versions=expected_versions,
            actor=actor,
            operation_id=operation_id,
            now_ms=now_ms,
            reason=note,
        )
    if action == "restore_exempt":
        return restore_historical_exempt_records(
            state,
            event_ids=event_ids,
            expected_versions=expected_versions,
            actor=actor,
            operation_id=operation_id,
            now_ms=now_ms,
            reason=note,
        )
    raise ValueError(f"unsupported assignment reserve action: {action}")


def verify_assignment_write_preconditions(
    *,
    account: str,
    binding: str,
    action: str,
    event_ids: Sequence[str],
    stored_records: Mapping[str, Mapping[str, Any]],
    expected_binding: str | None = None,
    ledger_trade_events: Sequence[Mapping[str, Any]] | None = None,
    ledger_trusted: bool = True,
    require_live_verification: bool = False,
    market_day_status_fn: Callable[..., Any] | None = scheduled_market_day_status,
) -> None:
    """Verify current physical account binding and live ledger financial facts before any reserve write."""
    if not ledger_trusted:
        raise ValueError("assignment_ledger_untrusted")
    if require_live_verification and not str(expected_binding or "").strip():
        raise ValueError("assignment_current_binding_required")
    if expected_binding is not None and str(expected_binding).strip() != str(binding).strip():
        raise ValueError(
            f"assignment_reserve_binding_mismatch: stored={binding} current={expected_binding}"
        )
    if ledger_trade_events is None:
        if require_live_verification:
            raise ValueError("assignment_live_ledger_required")
        return
    live_facts = extract_short_put_assignment_facts(
        ledger_trade_events,
        account=account,
        binding=binding,
        tracked_event_ids=set(stored_records.keys()),
        market_day_status_fn=market_day_status_fn,
    )
    action_norm = str(action or "").strip().lower()
    for eid in event_ids:
        rec = stored_records.get(eid)
        if not isinstance(rec, Mapping):
            continue
        live_fact = live_facts.get(eid)
        if live_fact is None or bool(live_fact.get("is_voided")):
            raise ValueError(f"assignment_ledger_fact_stale:{eid}:missing_or_voided")
        if (
            action_norm == "recover_to_pending"
            and rec.get("status") == "conflict"
            and rec.get("conflict_kind") == "ownership_reassigned"
        ):
            if not bool(live_fact.get("authoritative_ownership_excluded")):
                raise ValueError(f"assignment_ledger_fact_stale:{eid}:ownership_restored")
            live_reason = str(live_fact.get("ownership_exclusion_reason") or "")
            stored_reason = str(rec.get("ownership_exclusion_reason") or "")
            if not stored_reason or live_reason != stored_reason:
                raise ValueError(f"assignment_ledger_fact_stale:{eid}:ownership_reason_changed")
            continue
        if bool(live_fact.get("authoritative_ownership_excluded")):
            raise ValueError(f"assignment_ledger_fact_stale:{eid}:ownership_reassigned")
        if action_norm == "recover_to_pending" and isinstance(rec.get("proposed_fact"), Mapping):
            expected_fin_fp = str(rec["proposed_fact"].get("financial_fact_fingerprint") or "")
        else:
            expected_fin_fp = str(rec.get("financial_fact_fingerprint") or "")
        live_fin_fp = str(live_fact.get("financial_fact_fingerprint") or "")
        if not expected_fin_fp or live_fin_fp != expected_fin_fp:
            raise ValueError(f"assignment_ledger_fact_stale:{eid}")


def execute_action_preview(
    *,
    preview_id: str,
    actor: str,
    channel: str,
    sender_id: str,
    conversation_id: str,
    operation_id: str,
    note: str = "",
    expected_binding: str | None = None,
    ledger_trade_events: Sequence[Mapping[str, Any]] | None = None,
    ledger_trusted: bool = True,
    require_live_verification: bool = False,
    runtime_root: str | Path | None = None,
    path: str | Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Commit a timed command preview inside BEGIN IMMEDIATE with full version/TTL/binding/ledger validation."""
    effective_ms = _now_ms(now_ms)
    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)

    with transaction(db_file, persist=True) as conn:
        row = conn.execute(
            "SELECT * FROM assignment_action_previews WHERE preview_id = ?",
            (str(preview_id or "").strip(),),
        ).fetchone()
        if row is None:
            raise ValueError("assignment_preview_not_found")
        if (
            row["channel"] != str(channel).strip()
            or row["sender_id"] != str(sender_id).strip()
            or row["conversation_id"] != str(conversation_id).strip()
        ):
            raise ValueError("assignment_preview_scope_mismatch")
        state = read_state(conn, row["account"])
        if state is None:
            raise ValueError("assignment_reserve_state_not_initialized")
        if state.get("binding") != row["binding"]:
            raise ValueError("assignment_reserve_binding_mismatch")

        # Check atomic recovery abort fence BEFORE executing any mutation.
        op_key_check = str(operation_id).strip()
        if op_key_check in (state.get("aborted_operations") or {}):
            raise ValueError(f"operation_aborted_by_recovery:{op_key_check}")

        # Check idempotent replay before expiry check if this exact operation already consumed this preview
        is_replay = row["consumed_operation_id"] == op_key_check
        if row["consumed_operation_id"] is not None:
            if not is_replay:
                raise ValueError("assignment_preview_already_consumed")
        elif effective_ms > int(row["expires_at_ms"]):
            raise ValueError("assignment_preview_expired")

        targets = json.loads(row["targets_json"])
        event_ids = [item["assignment_event_id"] for item in targets]
        if not is_replay:
            verify_assignment_write_preconditions(
                account=str(row["account"]),
                binding=str(state.get("binding") or ""),
                action=str(row["action"]),
                event_ids=event_ids,
                stored_records=state.get("records") or {},
                expected_binding=expected_binding,
                ledger_trade_events=ledger_trade_events,
                ledger_trusted=ledger_trusted,
                require_live_verification=require_live_verification,
            )
        expected_versions = {item["assignment_event_id"]: int(item["state_version"]) for item in targets}
        expected_ev = {item["assignment_event_id"]: str(item["evidence_fingerprint"]) for item in targets}
        expected_rounds = {
            item["assignment_event_id"]: str(item.get("confirmation_round_id") or "")
            for item in targets
        }
        updated_state, receipt = _apply_domain_action(
            state,
            action=str(row["action"]),
            event_ids=event_ids,
            expected_versions=expected_versions,
            expected_evidence_fingerprints=expected_ev,
            expected_rounds=expected_rounds,
            actor=actor,
            operation_id=operation_id,
            now_ms=effective_ms,
            note=note,
        )
        queued_cards: list[str] = []
        op_key = str(operation_id).strip()
        if not receipt.get("idempotent_replay"):
            queued_cards = _mark_affected_cards_for_patch(
                conn,
                account=row["account"],
                records=updated_state["records"],
                affected_event_ids=event_ids,
                now_ms=effective_ms,
            )
            full_receipt = {
                **receipt,
                "preview_id": row["preview_id"],
                "queued_patch_card_ids": queued_cards,
                "summary": assignment_reserve_summary(updated_state),
            }
            op_entry = (updated_state.get("operations") or {}).get(op_key)
            if isinstance(op_entry, dict):
                op_entry["receipt"] = dict(full_receipt)
            save_state(conn, row["account"], updated_state)
            conn.execute(
                "UPDATE assignment_action_previews SET consumed_operation_id = ? WHERE preview_id = ?",
                (op_key, row["preview_id"]),
            )
            return full_receipt
        return {
            **receipt,
            "preview_id": receipt.get("preview_id") or row["preview_id"],
            "queued_patch_card_ids": list(receipt.get("queued_patch_card_ids") or []),
            "summary": receipt.get("summary") or assignment_reserve_summary(updated_state),
        }


def execute_card_action(
    *,
    card_id: str,
    card_version: int,
    action: str,
    event_ids: Sequence[str],
    expected_versions: Mapping[str, int],
    actor: str,
    operation_id: str,
    expected_evidence_fingerprints: Mapping[str, str] | None = None,
    expected_rounds: Mapping[str, str] | None = None,
    expected_account: str | None = None,
    expected_binding: str | None = None,
    ledger_trade_events: Sequence[Mapping[str, Any]] | None = None,
    ledger_trusted: bool = True,
    require_live_verification: bool = False,
    note: str = "",
    runtime_root: str | Path | None = None,
    path: str | Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Commit a card callback action validating active card_version, binding, ledger facts, and record state_version."""
    effective_ms = _now_ms(now_ms)
    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)

    with transaction(db_file, persist=True) as conn:
        card = conn.execute(
            "SELECT * FROM assignment_notification_cards WHERE card_id = ?",
            (str(card_id or "").strip(),),
        ).fetchone()
        if card is None:
            raise ValueError("assignment_card_not_found")
        account = str(card["account"]).strip().lower()
        if expected_account is not None and str(expected_account).strip():
            if str(expected_account).strip().lower() != account:
                raise ValueError(
                    f"assignment_card_account_mismatch: card={account} payload={expected_account}"
                )
        state = read_state(conn, account)
        if state is None:
            raise ValueError("assignment_reserve_state_not_initialized")

        # Allow exact idempotent replay of the same operation_id even after card_version bumped.
        existing_op = (state.get("operations") or {}).get(str(operation_id or "").strip())
        if existing_op is None:
            if str(card["card_state"]) not in {"active", "patch_pending", "patch_unknown"}:
                raise ValueError(f"assignment_card_not_active: state={card['card_state']}")
            if int(card["card_version"]) != int(card_version):
                raise ValueError(
                    f"assignment_card_version_stale: expected={card['card_version']} got={card_version}"
                )
            bound_ids = set(json.loads(card["bound_event_ids_json"]))
            if not set(event_ids).issubset(bound_ids):
                raise ValueError("assignment_card_event_scope_mismatch")
            card_ccy = str(card["currency"] or "").strip().upper()
            stored_recs = state.get("records") or {}
            for eid in event_ids:
                rec_c = stored_recs.get(eid)
                if isinstance(rec_c, Mapping):
                    rec_ccy = str(rec_c.get("currency") or "").strip().upper()
                    if card_ccy and rec_ccy and rec_ccy != card_ccy:
                        raise ValueError(
                            f"assignment_card_currency_mismatch: card={card_ccy} record={rec_ccy} event={eid}"
                        )
            verify_assignment_write_preconditions(
                account=account,
                binding=str(state.get("binding") or ""),
                action=str(action or "").strip().lower(),
                event_ids=event_ids,
                stored_records=state.get("records") or {},
                expected_binding=expected_binding,
                ledger_trade_events=ledger_trade_events,
                ledger_trusted=ledger_trusted,
                require_live_verification=require_live_verification,
            )

        updated_state, receipt = _apply_domain_action(
            state,
            action=str(action or "").strip().lower(),
            event_ids=event_ids,
            expected_versions=expected_versions,
            expected_evidence_fingerprints=expected_evidence_fingerprints or {},
            expected_rounds=expected_rounds or {},
            actor=actor,
            operation_id=operation_id,
            now_ms=effective_ms,
            note=note,
        )
        queued_cards: list[str] = []
        if not receipt.get("idempotent_replay"):
            save_state(conn, account, updated_state)
            queued_cards = _mark_affected_cards_for_patch(
                conn,
                account=account,
                records=updated_state["records"],
                affected_event_ids=event_ids,
                now_ms=effective_ms,
            )
        return {
            **receipt,
            "card_id": card["card_id"],
            "queued_patch_card_ids": queued_cards,
            "summary": assignment_reserve_summary(updated_state),
        }


def verify_current_assignment_reserves_local(
    *,
    account: str,
    context: Mapping[str, Any],
    runtime_root: str | Path | None,
    trade_events: Sequence[Mapping[str, Any]] | None = None,
    decision_state_fingerprint: str | None = None,
    path: str | Path | None = None,
    now_ms: int | None = None,
    market_day_status_fn: Callable[..., Mapping[str, Any]] | None = scheduled_market_day_status,
) -> dict[str, Any] | None:
    """Pure local mode=ro verification against live assignment_cash_reserves.sqlite3 & ledger events.

    Zero network calls, zero writes. Returns current summary on match; raises ValueError on drift.
    """
    if context.get("portfolio_source_name") != "futu":
        return None
    reserve = context.get("assignment_cash_reserve")
    if reserve is None:
        raise ValueError("assignment cash reserve missing; repreview required")
    if not isinstance(reserve, Mapping) or reserve.get("status") != "available":
        raise ValueError("assignment cash reserve unavailable; repreview required")
    expected_fp = reserve.get("state_fingerprint")
    if not expected_fp:
        raise ValueError("assignment cash reserve fingerprint missing; repreview required")
    if runtime_root is None and path is None:
        raise ValueError("assignment cash reserve runtime_root missing; repreview required")

    bound_root = context.get("reserve_runtime_root")
    if bound_root and runtime_root is not None:
        if Path(str(bound_root)).resolve() != Path(runtime_root).resolve():
            raise ValueError("assignment cash reserve runtime_root mismatch; repreview required")

    authority = context.get("capacity_authority") if isinstance(context.get("capacity_authority"), Mapping) else {}
    expected_binding = str(
        reserve.get("binding")
        or (f"futu:{authority.get('trd_env')}:{authority.get('futu_account_id')}" if authority.get("futu_account_id") else "")
    ).strip()
    if not expected_binding:
        raise ValueError("assignment cash reserve physical binding missing; repreview required")

    if decision_state_fingerprint:
        wm = reserve.get("ledger_watermark")
        bound_fp = wm.get("decision_state_fingerprint") if isinstance(wm, Mapping) else None
        if bound_fp and bound_fp != decision_state_fingerprint:
            raise ValueError("assignment cash reserve ledger fingerprint mismatch; repreview required")

    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)
    if trade_events is not None:
        current_summary = observe_assignment_cash_reserves(
            account=account,
            binding=expected_binding,
            trade_events=trade_events,
            path=db_file,
            persist=False,
            now_ms=now_ms,
            market_day_status_fn=market_day_status_fn,
        )
    else:
        with transaction(db_file, persist=False) as conn:
            stored = read_state(conn, account)
        if stored is None:
            current_summary = assignment_reserve_summary(
                {
                    "account": str(account or "").strip().lower(),
                    "binding": expected_binding,
                    "bootstrap_status": "uninitialized_conservative",
                    "records": {},
                }
            )
        else:
            if stored.get("binding") != expected_binding:
                raise ValueError("assignment cash reserve physical binding changed; repreview required")
            current_summary = assignment_reserve_summary(stored)

    if current_summary.get("status") != "available":
        raise ValueError("assignment cash reserve currently unavailable; repreview required")
    if current_summary.get("binding") != expected_binding:
        raise ValueError("assignment cash reserve binding changed; repreview required")
    if current_summary.get("state_fingerprint") != expected_fp:
        raise ValueError("assignment cash reserve state changed; repreview required")
    return current_summary


__all__ = [
    "DEFAULT_PREVIEW_TTL_SEC",
    "collect_readonly_assignment_evidence",
    "create_action_preview",
    "database_path",
    "execute_action_preview",
    "execute_card_action",
    "fence_or_read_operation_in_reserve_store",
    "observe_assignment_cash_reserves",
    "persisted_state_fingerprint_for_row",
    "read_card_row",
    "read_state",
    "save_state",
    "transaction",
    "verify_assignment_write_preconditions",
    "verify_current_assignment_reserves_local",
]
