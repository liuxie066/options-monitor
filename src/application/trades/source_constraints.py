from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from src.infrastructure.private_storage import open_zero_mutation_sqlite_readonly


TRADE_EVIDENCE_SET_REF_PREFIX = "trade-inbox-evidence-set:v1:"
_TRADE_INBOX_EVIDENCE_BATCH_SIZE = 400


def read_account_trade_source_constraints(
    path: str | Path,
    *,
    account: str,
    trade_events: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Read the account's durable source versions without changing the Inbox."""
    from domain.domain.decision_state_fingerprint import canonical_sha256
    from domain.domain.trade_execution import structured_deal_keys_from_ledger_event

    account_value = str(account or "").strip().lower()
    if not account_value:
        raise ValueError("account is required")
    events = [dict(event) for event in trade_events]
    related_keys: set[str] = set()
    required_inbox_ids: set[str] = set()
    has_account_events = False
    for event in events:
        if str(event.get("account") or "").strip().lower() != account_value:
            continue
        raw = event.get("raw_payload")
        if not isinstance(raw, Mapping):
            continue
        execution = raw.get("execution_input")
        for holder in (raw, execution if isinstance(execution, Mapping) else {}):
            for ref in holder.get("evidence_refs") or []:
                if isinstance(ref, str) and ref.startswith(TRADE_EVIDENCE_SET_REF_PREFIX):
                    required_inbox_ids.add(ref.removeprefix(TRADE_EVIDENCE_SET_REF_PREFIX))
        keys = structured_deal_keys_from_ledger_event(dict(event))
        if keys:
            has_account_events = True
            related_keys.update(keys)
        elif raw.get("execution_input") or raw.get("futu_account_id"):
            has_account_events = True

    inbox_path = Path(path)
    if not inbox_path.exists():
        return {
            "status": "unavailable" if has_account_events else "trusted",
            "reason_codes": ["trade_source_inbox_unavailable"] if has_account_events else [],
            "evidence_fingerprint": canonical_sha256([]),
            "inbox_ids": [],
        }
    with open_zero_mutation_sqlite_readonly(
        inbox_path, allow_in_place_active_wal=True, timeout=30.0
    ) as conn:
        required = {"trade_inbox", "trade_inbox_evidence"}
        tables = {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not required.issubset(tables):
            raise ValueError("trade source inbox schema unavailable")
        inbox_rows = conn.execute(
            """SELECT inbox_id, broker_deal_key, payload_json,
                      status, result_reason, payload_version
               FROM trade_inbox
               ORDER BY inbox_id"""
        ).fetchall()

        matched_inbox_rows: list[tuple[str, str, str, str, int]] = []
        reasons: set[str] = set()
        inbox_ids: set[str] = set()
        source_rows: dict[str, dict[str, str]] = {}
        row_conflicts: dict[str, str] = {}
        for row in inbox_rows:
            payload = json.loads(row["payload_json"])
            execution = payload.get("execution_input")
            execution = execution if isinstance(execution, Mapping) else payload
            account_ref = execution.get("broker_account_ref")
            account_ref = account_ref if isinstance(account_ref, Mapping) else {}
            label = str(
                account_ref.get("account_label")
                or payload.get("internal_account")
                or (payload.get("_trade_intake_source") or {}).get("account")
                or payload.get("account")
                or ""
            ).strip().lower()
            key = str(row["broker_deal_key"] or "")
            if label != account_value and key not in related_keys:
                continue
            if label and label != account_value:
                reasons.add("trade_source_account_conflict")
            inbox_id = str(row["inbox_id"])
            inbox_ids.add(inbox_id)
            source_rows[inbox_id] = {"inbox_id": inbox_id, "broker_deal_key": key}
            matched_inbox_rows.append(
                (
                    inbox_id,
                    key,
                    str(row["status"]),
                    str(row["result_reason"] or ""),
                    int(row["payload_version"]),
                )
            )
            if row["status"] == "conflict":
                row_conflicts[inbox_id] = str(row["result_reason"] or "trade_source_conflict")

        matched_ids = [item[0] for item in matched_inbox_rows]
        evidence_by_inbox_id: dict[str, list[sqlite3.Row]] = {}
        for offset in range(0, len(matched_ids), _TRADE_INBOX_EVIDENCE_BATCH_SIZE):
            batch = matched_ids[offset : offset + _TRADE_INBOX_EVIDENCE_BATCH_SIZE]
            placeholders = ",".join("?" for _ in batch)
            ev_rows = conn.execute(
                f"""SELECT inbox_id, source, payload_hash, evidence_id, evidence_json
                    FROM trade_inbox_evidence
                    WHERE inbox_id IN ({placeholders})
                    ORDER BY inbox_id, source, payload_hash""",
                batch,
            ).fetchall()
            for ev_row in ev_rows:
                evidence_by_inbox_id.setdefault(str(ev_row["inbox_id"]), []).append(ev_row)

    evidence: list[dict[str, Any]] = []
    for inbox_id, key, inbox_status, result_reason, payload_version in matched_inbox_rows:
        ev_rows = evidence_by_inbox_id.get(inbox_id)
        if not ev_rows:
            evidence.append({
                "inbox_id": inbox_id,
                "broker_deal_key": key,
                "inbox_status": inbox_status,
                "result_reason": result_reason,
                "payload_version": payload_version,
                "source": "",
                "payload_hash": "",
                "evidence_id": "",
                "evidence_json": "",
            })
            reasons.add("trade_source_evidence_missing")
            continue
        for ev_row in ev_rows:
            evidence.append({
                "inbox_id": inbox_id,
                "broker_deal_key": key,
                "inbox_status": inbox_status,
                "result_reason": result_reason,
                "payload_version": payload_version,
                "source": str(ev_row["source"] or ""),
                "payload_hash": str(ev_row["payload_hash"] or ""),
                "evidence_id": str(ev_row["evidence_id"] or ""),
                "evidence_json": str(ev_row["evidence_json"] or ""),
            })
            if not ev_row["payload_hash"] or not ev_row["evidence_id"]:
                reasons.add("trade_source_evidence_missing")
    evidence_fingerprint = canonical_sha256(evidence)
    targets = {
        str(event.get("event_id") or ""): event
        for event in events
        if str(event.get("account") or "").strip().lower() == account_value
    }
    repair_pairs = {
        (str(raw.get("repair_event_id") or ""), str(raw.get("void_target_event_id") or ""))
        for event in events
        if str(event.get("account") or "").strip().lower() == account_value
        if isinstance((raw := event.get("raw_payload")), Mapping)
        and raw.get("mode") == "manual_repair_void"
    }
    resolved_ids: set[str] = set()
    for event in events:
        raw = event.get("raw_payload")
        if not isinstance(raw, Mapping) or raw.get("mode") != "manual_repair":
            continue
        target_id = str(raw.get("repair_target_event_id") or "")
        target = targets.get(target_id)
        resolution = raw.get("resolved_trade_source_evidence")
        if (
            target is None or event.get("account") != account_value
            or (str(event.get("event_id") or ""), target_id) not in repair_pairs
            or not isinstance(resolution, Mapping)
            or resolution.get("evidence_fingerprint") != evidence_fingerprint
        ):
            continue
        target_keys = structured_deal_keys_from_ledger_event(target)
        target_raw = target.get("raw_payload") or {}
        target_execution = target_raw.get("execution_input") if isinstance(target_raw, Mapping) else None
        target_refs = {
            ref.removeprefix(TRADE_EVIDENCE_SET_REF_PREFIX)
            for holder in (target_raw, target_execution)
            if isinstance(holder, Mapping)
            for ref in holder.get("evidence_refs") or []
            if isinstance(ref, str) and ref.startswith(TRADE_EVIDENCE_SET_REF_PREFIX)
        }
        prior_resolution = target_raw.get("resolved_trade_source_evidence") if isinstance(target_raw, Mapping) else None
        if isinstance(prior_resolution, Mapping):
            target_refs.update(str(value) for value in prior_resolution.get("inbox_ids") or [])
        allowed_ids = {
            inbox_id for inbox_id, source_row in source_rows.items()
            if inbox_id in target_refs or source_row["broker_deal_key"] in target_keys
        }
        resolved_ids.update(str(value) for value in resolution.get("inbox_ids") or []
                            if str(value) in allowed_ids)
    reasons.update(reason for inbox_id, reason in row_conflicts.items() if inbox_id not in resolved_ids)
    if required_inbox_ids - inbox_ids:
        reasons.add("trade_source_inbox_incomplete")
    return {
        "status": "trusted" if not reasons else "conflict",
        "reason_codes": sorted(reasons),
        "evidence_fingerprint": evidence_fingerprint,
        "inbox_ids": sorted(inbox_ids),
        "source_rows": sorted(source_rows.values(), key=lambda item: item["inbox_id"]),
    }


def execution_chronology_key(payload: dict[str, Any]) -> float:
    from datetime import datetime
    from domain.domain.trade_execution import canonical_trade_execution_content
    occurred = canonical_trade_execution_content(payload)["economic"].get("occurred_at_utc")
    try:
        return datetime.fromisoformat(str(occurred).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return float("-inf")
