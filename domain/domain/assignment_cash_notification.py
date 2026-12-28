"""Pure domain planner for OM Bot independent Short Put assignment reserve notifications.

Rules:
- Groups pending and recoverable-conflict (post_confirm_fact_change) records by (account, currency).
- Cadence:
  1) initial: any actionable record never successfully delivered (notified_at_ms is None)
  2) evidence_changed: any actionable record whose current evidence_fingerprint differs from
     last_notified_evidence_fingerprint, or newly entered recoverable conflict
  3) overdue_once: any pending record whose expected_settlement_date < today in origin market TZ
     and overdue_notified_at_ms is None (triggers exactly once on confirmed sent!)
  4) weekly_summary: any pending record with overdue_notified_at_ms set, current week_bucket
     strictly after last_weekly_bucket, and elapsed >= 7 days since last reminder
- Delivery receipts are decoupled from plan computation:
  - Only confirmed 'sent' advances reminder markers.
  - 'failed' leaves markers untouched and schedules retry with same idempotency_key.
  - 'unknown' freezes delivery (never blindly sends a duplicate card).
- In-flight send & PATCH receipt reconciliation verifies sent/patched rendered fingerprint
  against live desired_rendered_fingerprint so concurrent confirmations never leave stale cards.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from domain.domain.decision_state_fingerprint import canonical_sha256

_MARKET_TIMEZONES = {"US": "America/New_York", "HK": "Asia/Hong_Kong", "CN": "Asia/Shanghai"}
_WEEKLY_INTERVAL_MS = 7 * 86_400_000


def _market_local_date(now_ms: int, origin_market: str) -> date:
    tz_name = _MARKET_TIMEZONES.get(str(origin_market or "").strip().upper(), "UTC")
    return datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).astimezone(ZoneInfo(tz_name)).date()


def week_bucket_for_ms(now_ms: int, origin_market: str = "UTC") -> str:
    local_d = _market_local_date(now_ms, origin_market)
    iso_year, iso_week, _ = local_d.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def is_actionable_for_notification(record: Mapping[str, Any]) -> bool:
    status = str(record.get("status") or "")
    if status == "pending":
        return True
    if status == "conflict" and str(record.get("conflict_kind") or "") in {
        "post_confirm_fact_change",
        "ownership_reassigned",
    }:
        return True
    return False


def is_record_overdue(record: Mapping[str, Any], *, now_ms: int) -> bool:
    if str(record.get("status") or "") != "pending":
        return False
    expected = str(record.get("expected_settlement_date") or "").strip()
    if not expected:
        return False
    try:
        expected_d = date.fromisoformat(expected[:10])
    except ValueError:
        return False
    today_local = _market_local_date(now_ms, str(record.get("origin_market") or "US"))
    return today_local > expected_d


def group_records_by_account_currency(
    records: Mapping[str, Mapping[str, Any]],
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for eid in sorted(records.keys()):
        rec = records[eid]
        if not isinstance(rec, Mapping):
            continue
        if not is_actionable_for_notification(rec):
            continue
        account = str(rec.get("account") or "").strip().lower()
        currency = str(rec.get("currency") or "").strip().upper()
        if not account or not currency:
            continue
        groups.setdefault((account, currency), []).append(dict(rec))
    return groups


def desired_card_state_for_events(
    *,
    account: str,
    currency: str,
    bound_event_ids: Sequence[str],
    records: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute canonical desired rendered snapshot & fingerprint for a card's bound events."""
    card_ccy = str(currency or "").strip().upper()
    items: list[dict[str, Any]] = []
    all_terminal = True
    for eid in sorted(set(str(x) for x in bound_event_ids if str(x).strip())):
        rec = records.get(eid)
        if not isinstance(rec, Mapping):
            continue
        rec_ccy = str(rec.get("currency") or "").strip().upper()
        if rec_ccy and card_ccy and rec_ccy != card_ccy:
            # Record migrated to another currency -> non-actionable on this old-currency card!
            items.append(
                {
                    "assignment_event_id": eid,
                    "symbol": rec.get("symbol"),
                    "contracts": rec.get("contracts"),
                    "strike": rec.get("strike"),
                    "expiration_ymd": rec.get("expiration_ymd"),
                    "principal": rec.get("principal"),
                    "known_fee": rec.get("known_fee"),
                    "fee_status": rec.get("fee_status"),
                    "reserved_amount": rec.get("reserved_amount"),
                    "expected_settlement_date": rec.get("expected_settlement_date"),
                    "status": "migrated_currency",
                    "migrated_to_currency": rec_ccy,
                    "conflict_kind": None,
                    "ownership_exclusion_reason": None,
                    "state_version": int(rec.get("state_version") or 0),
                    "evidence_fingerprint": rec.get("evidence_fingerprint"),
                    "proposed_reserved_amount": None,
                    "proposed_currency": None,
                }
            )
            continue
        status = str(rec.get("status") or "")
        if status not in {"confirmed", "voided", "historical_exempt"}:
            all_terminal = False
        proposed = rec.get("proposed_fact") if isinstance(rec.get("proposed_fact"), Mapping) else None
        items.append(
            {
                "assignment_event_id": eid,
                "symbol": rec.get("symbol"),
                "contracts": rec.get("contracts"),
                "strike": rec.get("strike"),
                "expiration_ymd": rec.get("expiration_ymd"),
                "principal": rec.get("principal"),
                "known_fee": rec.get("known_fee"),
                "fee_status": rec.get("fee_status"),
                "reserved_amount": rec.get("reserved_amount"),
                "expected_settlement_date": rec.get("expected_settlement_date"),
                "status": status,
                "conflict_kind": rec.get("conflict_kind"),
                "ownership_exclusion_reason": rec.get("ownership_exclusion_reason"),
                "state_version": int(rec.get("state_version") or 0),
                "evidence_fingerprint": rec.get("evidence_fingerprint"),
                "proposed_reserved_amount": proposed.get("reserved_amount") if proposed else None,
                "proposed_currency": (
                    str(proposed.get("currency") or "").strip().upper() or None
                    if proposed
                    else None
                ),
            }
        )
    if not items:
        all_terminal = True
    payload = {
        "account": str(account or "").strip().lower(),
        "currency": str(currency or "").strip().upper(),
        "all_terminal": all_terminal,
        "items": items,
    }
    return {
        **payload,
        "rendered_fingerprint": canonical_sha256(payload),
    }


def plan_notification_triggers(
    *,
    account: str,
    currency: str,
    group_records: Sequence[Mapping[str, Any]],
    reminder_markers: Mapping[str, Mapping[str, Any]],
    now_ms: int,
) -> dict[str, Any] | None:
    """Plan the highest-priority due notification trigger for one (account, currency) group.

    Priority: initial > evidence_changed > overdue_once > weekly_summary.
    """
    actionable = [dict(rec) for rec in group_records if is_actionable_for_notification(rec)]
    if not actionable:
        return None

    initial_ids: list[str] = []
    changed_ids: list[str] = []
    overdue_ids: list[str] = []
    weekly_ids: list[str] = []

    origin_market = str(actionable[0].get("origin_market") or ("HK" if currency == "HKD" else "US"))
    current_week_bucket = week_bucket_for_ms(now_ms, origin_market)

    for rec in actionable:
        eid = str(rec["assignment_event_id"])
        marker = reminder_markers.get(eid) or {}
        notified_at = marker.get("notified_at_ms")
        last_ev_fp = marker.get("last_notified_evidence_fingerprint")
        last_status = marker.get("last_notified_status")
        cur_ev_fp = str(rec.get("evidence_fingerprint") or "")
        cur_status = str(rec.get("status") or "")

        if notified_at is None:
            initial_ids.append(eid)
            continue
        if last_ev_fp != cur_ev_fp or last_status != cur_status:
            changed_ids.append(eid)
            continue
        if is_record_overdue(rec, now_ms=now_ms):
            overdue_at = marker.get("overdue_notified_at_ms")
            if overdue_at is None:
                overdue_ids.append(eid)
            else:
                last_week_bucket = str(marker.get("last_weekly_bucket") or "")
                last_reminder_ms = max(
                    int(marker.get("last_reminded_at_ms") or 0),
                    int(marker.get("last_weekly_summary_at_ms") or 0),
                    int(overdue_at or 0),
                    int(notified_at or 0),
                )
                if current_week_bucket > last_week_bucket and (now_ms - last_reminder_ms) >= _WEEKLY_INTERVAL_MS:
                    weekly_ids.append(eid)

    trigger_kind: str | None = None
    trigger_event_ids: list[str] = []
    week_bucket: str | None = None

    if initial_ids:
        trigger_kind = "initial"
        trigger_event_ids = sorted(initial_ids)
    elif changed_ids:
        trigger_kind = "evidence_changed"
        trigger_event_ids = sorted(changed_ids)
    elif overdue_ids:
        trigger_kind = "overdue_once"
        trigger_event_ids = sorted(overdue_ids)
    elif weekly_ids:
        trigger_kind = "weekly_summary"
        trigger_event_ids = sorted(weekly_ids)
        week_bucket = current_week_bucket

    if trigger_kind is None:
        return None

    all_event_ids = sorted(str(rec["assignment_event_id"]) for rec in actionable)
    batch_state_fp = canonical_sha256(
        {
            "account": account,
            "currency": currency,
            "records": [
                {
                    "assignment_event_id": rec["assignment_event_id"],
                    "status": rec.get("status"),
                    "state_version": rec.get("state_version"),
                    "evidence_fingerprint": rec.get("evidence_fingerprint"),
                    "conflict_kind": rec.get("conflict_kind"),
                }
                for rec in sorted(actionable, key=lambda r: str(r["assignment_event_id"]))
            ],
        }
    )
    idempotency_key = canonical_sha256(
        {
            "group_key": f"{account}:{currency}",
            "trigger_kind": trigger_kind,
            "week_bucket": week_bucket,
            "trigger_event_ids": trigger_event_ids,
            "batch_state_fingerprint": batch_state_fp,
        }
    )
    return {
        "group_key": f"{account}:{currency}",
        "account": account,
        "currency": currency,
        "trigger_kind": trigger_kind,
        "week_bucket": week_bucket,
        "trigger_event_ids": trigger_event_ids,
        "target_event_ids": all_event_ids,
        "batch_state_fingerprint": batch_state_fp,
        "idempotency_key": idempotency_key,
    }


def reconcile_send_receipt(
    *,
    sent_rendered_fingerprint: str,
    current_desired_rendered_fingerprint: str,
    all_terminal: bool,
    current_card_version: int,
    provider_message_id: str | None,
    outcome: str,
    sent_card_version: int | None = None,
) -> dict[str, Any]:
    """Reconcile a delayed/in-flight send receipt against live desired card state and card version."""
    norm_outcome = str(outcome or "").strip().lower()
    if norm_outcome == "sent" and provider_message_id:
        version_matched = (
            sent_card_version is None or int(sent_card_version) == int(current_card_version)
        )
        if sent_rendered_fingerprint == current_desired_rendered_fingerprint and version_matched:
            return {
                "card_state": "completed" if all_terminal else "active",
                "card_version": int(current_card_version),
                "provider_message_id": str(provider_message_id),
                "last_rendered_fingerprint": sent_rendered_fingerprint,
                "desired_rendered_fingerprint": current_desired_rendered_fingerprint,
                "needs_immediate_patch": False,
            }
        # State or card_version mutated while send was in flight!
        # Save message_id, bump card_version to invalidate old buttons, and enqueue immediate PATCH.
        return {
            "card_state": "patch_pending",
            "card_version": int(current_card_version) + 1,
            "provider_message_id": str(provider_message_id),
            "last_rendered_fingerprint": sent_rendered_fingerprint,
            "desired_rendered_fingerprint": current_desired_rendered_fingerprint,
            "needs_immediate_patch": True,
        }
    if norm_outcome == "unknown":
        return {
            "card_state": "send_unknown",
            "card_version": int(current_card_version),
            "provider_message_id": provider_message_id,
            "last_rendered_fingerprint": None,
            "desired_rendered_fingerprint": current_desired_rendered_fingerprint,
            "needs_immediate_patch": False,
        }
    return {
        "card_state": "send_failed",
        "card_version": int(current_card_version),
        "provider_message_id": None,
        "last_rendered_fingerprint": None,
        "desired_rendered_fingerprint": current_desired_rendered_fingerprint,
        "needs_immediate_patch": False,
    }


def reconcile_patch_receipt(
    *,
    patched_rendered_fingerprint: str,
    current_desired_rendered_fingerprint: str,
    all_terminal: bool,
    outcome: str,
) -> dict[str, Any]:
    """Reconcile a PATCH receipt against live desired state (never confirm stale version)."""
    norm_outcome = str(outcome or "").strip().lower()
    if norm_outcome == "sent":
        if patched_rendered_fingerprint == current_desired_rendered_fingerprint:
            return {
                "card_state": "completed" if all_terminal else "active",
                "last_rendered_fingerprint": patched_rendered_fingerprint,
                "needs_followup_patch": False,
            }
        # Another mutation happened while PATCH was in flight: record what we patched, keep patch_pending!
        return {
            "card_state": "patch_pending",
            "last_rendered_fingerprint": patched_rendered_fingerprint,
            "needs_followup_patch": True,
        }
    if norm_outcome == "unknown":
        return {
            "card_state": "patch_unknown",
            "last_rendered_fingerprint": None,
            "needs_followup_patch": True,
        }
    return {
        "card_state": "patch_pending",
        "last_rendered_fingerprint": None,
        "needs_followup_patch": True,
    }


__all__ = [
    "desired_card_state_for_events",
    "group_records_by_account_currency",
    "is_actionable_for_notification",
    "is_record_overdue",
    "plan_notification_triggers",
    "reconcile_patch_receipt",
    "reconcile_send_receipt",
    "week_bucket_for_ms",
]
