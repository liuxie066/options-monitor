"""Application orchestration for OM Bot independent Short Put assignment reserve notifications.

- Merged by (account, currency) into one interactive card / message.
- Sweeps patch_pending & patch_unknown cards FIRST on every cycle (enforcing current authorized
  recipient route), even when 0 pending records remain.
- Reconciles delayed/in-flight send & PATCH receipts against live desired_rendered_fingerprint inside
  BEGIN IMMEDIATE so concurrent confirmations or undos never leave stale active cards.
- Strictly updates reminder markers ONLY on confirmed 'sent' (never on 'failed' or 'unknown'),
  using sent-time snapshots and advancing overdue/weekly clocks ONLY for trigger_event_ids.
- Atomic BEGIN IMMEDIATE delivery claiming with conditional CAS prevents backoff bypass and
  duplicate retries; transient/network/timeout exceptions (including FeishuTransientError) are
  classified as 'unknown' rather than definite 'failed'.
- Lease-expired 'send_started' rows transition to 'unknown' (no blind resend) and can be cleanly
  resolved via admin-authorized resolve_unknown_delivery().
- Enforces admin write authorization (enforce_trade_write_allowed), authoritative card account,
  current physical binding, and trusted live ledger financial fact verification on card callbacks.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import socket
from typing import Any, Callable, Mapping, Sequence
from urllib.error import URLError
from uuid import uuid4

from domain.domain.assignment_cash_notification import (
    desired_card_state_for_events,
    group_records_by_account_currency,
    plan_notification_triggers,
    reconcile_patch_receipt,
    reconcile_send_receipt,
)
from domain.domain.assignment_cash_reserve import (
    TEMPORARY_DOUBLE_SUPPRESSION_NOTICE,
    extract_short_put_assignment_facts,
    reconcile_assignment_reserves,
)
from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.option_position_identity import normalize_currency
from src.application.agent_tool_contracts import AgentToolError
from src.application.assignment_cash_reserve import (
    collect_readonly_assignment_evidence,
    database_path,
    execute_card_action,
    observe_assignment_cash_reserves,
    read_card_row,
    read_state,
    save_state,
    transaction,
)
from src.application.assignment_cash_reserve_bridge import load_live_assignment_write_context
from src.application.bot.control.operation_policy import (
    InboundOperationPolicy,
    enforce_trade_write_allowed,
)
from src.application.bot.control.policy import check_sender_allowed
from src.application.scheduled_market_calendar import scheduled_market_day_status
from src.infrastructure.feishu_bitable import (
    FeishuAuthError,
    FeishuError,
    FeishuPermanentError,
    FeishuPermissionError,
    FeishuRateLimitError,
    FeishuTransientError,
)


_DEFAULT_RETRY_BACKOFF_MS = 5 * 60 * 1000
_DEFAULT_SEND_LEASE_MS = 5 * 60 * 1000
_TRIGGER_LABELS = {
    "initial": "首次指派扣款待核销",
    "evidence_changed": "指派核销证据/冲突变化",
    "overdue_once": "已超预计交收日提醒",
    "weekly_summary": "未核销指派每周汇总",
}


def _now_ms(now_ms: int | None = None) -> int:
    if now_ms is not None:
        return int(now_ms)
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _classify_transport_exception(exc: BaseException) -> str:
    """Distinguish definite pre-delivery rejection ('failed') from uncertain delivery ('unknown').

    Only unambiguous client/auth/permission rejections (or explicit non-zero Feishu API error codes)
    are 'failed'. HTTP 2xx with empty/unparseable body (e.g. FeishuPermanentError(code=None,
    http_status=200)), network/timeout/5xx/429 errors are strictly 'unknown' to prevent blind resends.
    """
    if isinstance(exc, (FeishuAuthError, FeishuPermissionError)):
        return "failed"
    if isinstance(exc, FeishuPermanentError):
        code = getattr(exc, "code", None)
        if code is not None and not isinstance(code, bool):
            return "failed"
        resp = getattr(exc, "response", None)
        http_status = (
            resp.get("http_status")
            if isinstance(resp, Mapping)
            else getattr(exc, "http_status", None)
        )
        if isinstance(http_status, int) and http_status in {400, 401, 403, 404, 405, 422}:
            return "failed"
        return "unknown"
    if isinstance(
        exc,
        (
            FeishuTransientError,
            FeishuRateLimitError,
            FeishuError,
            TimeoutError,
            socket.timeout,
            ConnectionError,
            URLError,
            OSError,
        ),
    ):
        return "unknown"
    resp = getattr(exc, "response", None)
    http_status = (
        resp.get("http_status")
        if isinstance(resp, Mapping)
        else getattr(exc, "http_status", None)
    )
    error_type = str(getattr(exc, "error_type", "") or "").lower()
    if (
        http_status in {200, 201, 202, 408, 429, 500, 502, 503, 504}
        or "timeout" in error_type
        or "connection" in error_type
    ):
        return "unknown"
    if isinstance(http_status, int) and http_status in {400, 401, 403, 404, 405, 422}:
        return "failed"
    return "unknown"


def _normalize_send_outcome(raw_res: Any) -> tuple[str, str | None, str | None]:
    """Strictly normalize send transport responses; missing/ambiguous receipts are 'unknown'."""
    if not isinstance(raw_res, Mapping):
        return "unknown", None, "send_receipt_missing_or_invalid"
    explicit = str(raw_res.get("outcome") or "").strip().lower()
    data = raw_res.get("data") if isinstance(raw_res.get("data"), Mapping) else {}
    message_id = str(raw_res.get("message_id") or data.get("message_id") or "").strip() or None
    error = str(raw_res.get("error") or raw_res.get("msg") or "").strip() or None

    if explicit in {"sent", "failed", "unknown"}:
        if explicit == "sent" and not message_id:
            return "unknown", None, error or "missing_provider_message_id"
        return explicit, message_id, error

    code = raw_res.get("code")
    if code is not None and not isinstance(code, bool):
        try:
            code_int = int(code)
        except (TypeError, ValueError):
            return "unknown", message_id, error or "invalid_provider_code"
        if code_int == 0:
            if not message_id:
                return "unknown", None, error or "missing_provider_message_id"
            return "sent", message_id, None
        return "failed", None, error or f"provider_code:{code_int}"

    if raw_res.get("ok") is True and raw_res.get("delivery_confirmed") is True:
        if not message_id:
            return "unknown", None, error or "missing_provider_message_id"
        return "sent", message_id, None
    if raw_res.get("ok") is False:
        return "failed", None, error or "send_failed"

    return "unknown", message_id, error or "ambiguous_send_receipt"


def _normalize_patch_outcome(raw_res: Any) -> str:
    """Strictly normalize PATCH transport responses; empty/None/missing outcome is NEVER 'sent'."""
    if not isinstance(raw_res, Mapping) or not raw_res:
        return "unknown"
    explicit = str(raw_res.get("outcome") or "").strip().lower()
    if explicit in {"sent", "failed", "unknown"}:
        return explicit
    code = raw_res.get("code")
    if code is not None and not isinstance(code, bool):
        try:
            return "sent" if int(code) == 0 else "failed"
        except (TypeError, ValueError):
            return "unknown"
    if raw_res.get("ok") is True and raw_res.get("delivery_confirmed") is True:
        return "sent"
    if raw_res.get("ok") is False:
        return "failed"
    return "unknown"


def render_assignment_card(
    *,
    card_id: str,
    card_version: int,
    account: str,
    currency: str,
    desired_state: Mapping[str, Any],
    records: Mapping[str, Mapping[str, Any]],
    trigger_kind: str | None = None,
) -> dict[str, Any]:
    """Build Feishu interactive card JSON (offline-testable, zero network side effects)."""
    all_terminal = bool(desired_state.get("all_terminal"))
    items = list(desired_state.get("items") or [])
    trigger_label = _TRIGGER_LABELS.get(str(trigger_kind or ""), "指派扣款确认")
    if all_terminal:
        title = f"OM · 指派扣款已全部确认 · {account} ({currency})"
        template = "green"
    else:
        title = f"OM · {trigger_label} · {account} ({currency})"
        template = "orange" if any(item.get("status") == "conflict" for item in items) else "blue"

    lines: list[str] = []
    if all_terminal:
        lines.append("本批 Short Put 指派扣款已全部核销或撤销，后续提醒已停止。")
    else:
        lines.append(TEMPORARY_DOUBLE_SUPPRESSION_NOTICE)
    lines.append("")

    pending_ids: list[str] = []
    expected_versions: dict[str, int] = {}
    expected_ev_fps: dict[str, str] = {}
    recover_conflict_ids: list[str] = []
    recover_conflict_versions: dict[str, int] = {}
    dismiss_conflict_ids: list[str] = []
    dismiss_conflict_versions: dict[str, int] = {}

    for item in items:
        eid = str(item["assignment_event_id"])
        status = str(item.get("status") or "")
        if status == "migrated_currency":
            migrated_ccy = str(item.get("migrated_to_currency") or "")
            lines.append(
                f"- **{item.get('symbol')}** {item.get('expiration_ymd')} Put {item.get('strike')} × {item.get('contracts')}张"
                f"｜已迁出至 {migrated_ccy}（请以对应币种卡片为准，本卡无可执行动作）"
            )
            continue
        try:
            known_fee_dec = Decimal(str(item.get("known_fee") or "0"))
        except (InvalidOperation, ValueError):
            known_fee_dec = Decimal("0")
        if item.get("fee_status") == "known":
            fee_note = f"含已知费用 {item.get('known_fee')}"
        elif known_fee_dec > 0:
            fee_note = f"含部分已知费用 {item.get('known_fee')}，其余费用待核"
        else:
            fee_note = "费用未知（暂仅预留本金）"
        settle_note = f"预计交收 {item['expected_settlement_date']}" if item.get("expected_settlement_date") else "预计交收日待核"
        status_label = {
            "pending": "待核销",
            "confirmed": "已核销",
            "voided": "已撤销",
            "conflict": f"冲突({item.get('conflict_kind') or 'conflict'})",
            "historical_exempt": "历史基线豁免",
        }.get(status, status)
        lines.append(
            f"- **{item.get('symbol')}** {item.get('expiration_ymd')} Put {item.get('strike')} × {item.get('contracts')}张"
            f"｜预留 {currency} {item.get('reserved_amount')}（本金 {item.get('principal')}，{fee_note}）"
            f"｜{settle_note}｜状态：{status_label}"
        )
        if status == "pending":
            pending_ids.append(eid)
            expected_versions[eid] = int(item.get("state_version") or 0)
            expected_ev_fps[eid] = str(item.get("evidence_fingerprint") or "")
        elif status == "conflict" and item.get("conflict_kind") == "post_confirm_fact_change":
            recover_conflict_ids.append(eid)
            recover_conflict_versions[eid] = int(item.get("state_version") or 0)
            prop_ccy = str(item.get("proposed_currency") or currency).strip().upper()
            lines.append(
                f"  ↳ 补费/更正后新预留额：{prop_ccy} {item.get('proposed_reserved_amount')}，需人工恢复待确认后再核销。"
            )
        elif status == "conflict" and item.get("conflict_kind") == "ownership_reassigned":
            dismiss_conflict_ids.append(eid)
            dismiss_conflict_versions[eid] = int(item.get("state_version") or 0)
            lines.append(
                f"  ↳ 账本已重归属至其他账户/券商（{item.get('ownership_exclusion_reason') or 'ownership_reassigned'}），需人工确认解除本户预留。"
            )

    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": "\n".join(lines).strip()},
    ]
    if not all_terminal:
        actions: list[dict[str, Any]] = []
        if pending_ids:
            actions.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": f"核销全部待确认 ({len(pending_ids)}笔)"},
                    "type": "primary",
                    "value": {
                        "om_callback_kind": "assignment_reserve",
                        "action": "confirm",
                        "card_id": card_id,
                        "card_version": int(card_version),
                        "account": account,
                        "currency": currency,
                        "event_ids": pending_ids,
                        "expected_versions": expected_versions,
                        "expected_evidence_fingerprints": expected_ev_fps,
                    },
                }
            )
            for eid in pending_ids:
                rec = records.get(eid) or {}
                actions.append(
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": f"仅核销 {rec.get('symbol', eid)} ({eid[-6:]})"},
                        "type": "default",
                        "value": {
                            "om_callback_kind": "assignment_reserve",
                            "action": "confirm",
                            "card_id": card_id,
                            "card_version": int(card_version),
                            "account": account,
                            "currency": currency,
                            "event_ids": [eid],
                            "expected_versions": {eid: expected_versions[eid]},
                            "expected_evidence_fingerprints": {eid: expected_ev_fps[eid]},
                        },
                    }
                )
        if recover_conflict_ids:
            actions.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": f"恢复补费冲突为待确认 ({len(recover_conflict_ids)}笔)"},
                    "type": "danger",
                    "value": {
                        "om_callback_kind": "assignment_reserve",
                        "action": "recover_to_pending",
                        "card_id": card_id,
                        "card_version": int(card_version),
                        "account": account,
                        "currency": currency,
                        "event_ids": recover_conflict_ids,
                        "expected_versions": recover_conflict_versions,
                    },
                }
            )
        if dismiss_conflict_ids:
            actions.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": f"确认已转外户并解除本户预留 ({len(dismiss_conflict_ids)}笔)"},
                    "type": "danger",
                    "value": {
                        "om_callback_kind": "assignment_reserve",
                        "action": "recover_to_pending",
                        "card_id": card_id,
                        "card_version": int(card_version),
                        "account": account,
                        "currency": currency,
                        "event_ids": dismiss_conflict_ids,
                        "expected_versions": dismiss_conflict_versions,
                    },
                }
            )
        if actions:
            elements.append({"tag": "action", "actions": actions})

    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
        "elements": elements,
    }


def _read_markers(conn: Any, account: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM assignment_notification_markers WHERE account = ?",
        (str(account or "").strip().lower(),),
    ).fetchall()
    return {str(row["assignment_event_id"]): dict(row) for row in rows}


def list_unknown_deliveries(
    conn: Any,
    account: str,
    *,
    now_ms: int | None = None,
    send_lease_ms: int = _DEFAULT_SEND_LEASE_MS,
) -> list[dict[str, Any]]:
    """Return deliveries currently blocking a group in 'unknown' or 'send_started' state."""
    if conn is None:
        return []
    effective_ms = _now_ms(now_ms)
    try:
        rows = conn.execute(
            """
            SELECT delivery_id, group_key, currency, trigger_kind, status,
                   card_id, provider_message_id, attempt_count, claim_token,
                   last_error, updated_at_ms
            FROM assignment_notification_deliveries
            WHERE account = ? AND status IN ('unknown', 'send_started')
            ORDER BY created_at_ms ASC
            """,
            (str(account or "").strip().lower(),),
        ).fetchall()
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        st = str(item.get("status") or "")
        item["resolvable"] = st == "unknown" or (
            st == "send_started"
            and (int(item.get("updated_at_ms") or 0) + int(send_lease_ms)) <= effective_ms
        )
        out.append(item)
    return out


def _advance_markers_on_sent(
    conn: Any,
    *,
    account: str,
    sent_records_snapshot: Mapping[str, Mapping[str, Any]],
    target_event_ids: Sequence[str],
    trigger_event_ids: Sequence[str],
    trigger_kind: str,
    week_bucket: str | None,
    now_ms: int,
) -> None:
    """Advance reminder markers strictly from the sent-time snapshot."""
    account_norm = str(account or "").strip().lower()
    existing = _read_markers(conn, account_norm)
    trigger_set = {str(eid).strip() for eid in trigger_event_ids if str(eid).strip()}
    for eid in target_event_ids:
        snap = sent_records_snapshot.get(eid)
        if not isinstance(snap, Mapping):
            continue
        prev = existing.get(eid) or {}
        notified_at = prev.get("notified_at_ms") or now_ms
        overdue_at = prev.get("overdue_notified_at_ms")
        last_weekly_bucket = prev.get("last_weekly_bucket")
        last_weekly_at = prev.get("last_weekly_summary_at_ms")
        if trigger_kind == "overdue_once" and eid in trigger_set and overdue_at is None:
            overdue_at = now_ms
        if trigger_kind == "weekly_summary" and eid in trigger_set and week_bucket:
            last_weekly_bucket = week_bucket
            last_weekly_at = now_ms
        conn.execute(
            """
            INSERT INTO assignment_notification_markers (
                account, assignment_event_id, notified_at_ms,
                last_notified_evidence_fingerprint, last_notified_status,
                overdue_notified_at_ms, last_weekly_bucket, last_weekly_summary_at_ms,
                last_reminded_at_ms, updated_at_ms
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account, assignment_event_id) DO UPDATE SET
                notified_at_ms = excluded.notified_at_ms,
                last_notified_evidence_fingerprint = excluded.last_notified_evidence_fingerprint,
                last_notified_status = excluded.last_notified_status,
                overdue_notified_at_ms = excluded.overdue_notified_at_ms,
                last_weekly_bucket = excluded.last_weekly_bucket,
                last_weekly_summary_at_ms = excluded.last_weekly_summary_at_ms,
                last_reminded_at_ms = excluded.last_reminded_at_ms,
                updated_at_ms = excluded.updated_at_ms
            """,
            (
                account_norm,
                eid,
                notified_at,
                str(snap.get("evidence_fingerprint") or ""),
                str(snap.get("status") or ""),
                overdue_at,
                last_weekly_bucket,
                last_weekly_at,
                now_ms,
                now_ms,
            ),
        )


def _patch_one_card(
    *,
    db_file: Path,
    account: str,
    card_id: str,
    patch_fn: Callable[..., Any],
    now_ms: int,
    retry_backoff_ms: int = _DEFAULT_RETRY_BACKOFF_MS,
    allowed_route_keys: Sequence[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Attempt one PATCH for a card after verifying current recipient route authorization."""
    with transaction(db_file, persist=False) as conn:
        if conn is None:
            return {"card_id": card_id, "outcome": "skipped", "reason": "db_missing"}
        card = conn.execute(
            "SELECT * FROM assignment_notification_cards WHERE card_id = ?",
            (card_id,),
        ).fetchone()
        state = read_state(conn, account)
    if card is None or state is None:
        return {"card_id": card_id, "outcome": "skipped", "reason": "card_or_state_missing"}
    if str(card["card_state"] or "") == "route_revoked":
        return {
            "card_id": card_id,
            "provider_message_id": str(card["provider_message_id"] or "").strip() or None,
            "outcome": "skipped",
            "card_state": "route_revoked",
            "reason": "route_already_revoked",
        }
    message_id = str(card["provider_message_id"] or "").strip()
    if not message_id:
        return {"card_id": card_id, "outcome": "skipped", "reason": "no_message_id"}

    if allowed_route_keys is not None:
        authorized = {str(r).strip() for r in allowed_route_keys if str(r).strip()}
        card_route = str(card["route_key"] or "").strip()
        if not card_route or card_route not in authorized:
            with transaction(db_file, persist=True) as conn:
                conn.execute(
                    """
                    UPDATE assignment_notification_cards
                    SET card_state = 'route_revoked',
                        next_patch_at_ms = NULL,
                        updated_at_ms = ?
                    WHERE card_id = ?
                    """,
                    (now_ms, card_id),
                )
            return {
                "card_id": card_id,
                "provider_message_id": message_id,
                "outcome": "skipped",
                "card_state": "route_revoked",
                "reason": "route_not_authorized",
            }

    bound_ids = json.loads(card["bound_event_ids_json"])
    desired = desired_card_state_for_events(
        account=account,
        currency=card["currency"],
        bound_event_ids=bound_ids,
        records=state.get("records") or {},
    )
    patched_fp = desired["rendered_fingerprint"]
    card_content = render_assignment_card(
        card_id=card_id,
        card_version=int(card["card_version"]),
        account=account,
        currency=card["currency"],
        desired_state=desired,
        records=state.get("records") or {},
    )

    try:
        raw_res = patch_fn(
            message_id=message_id,
            content=card_content,
            card_id=card_id,
            rendered_fingerprint=patched_fp,
        )
        outcome = _normalize_patch_outcome(raw_res)
    except Exception as exc:
        outcome = _classify_transport_exception(exc)

    with transaction(db_file, persist=True) as conn:
        live_state = read_state(conn, account) or state
        live_card = conn.execute(
            "SELECT * FROM assignment_notification_cards WHERE card_id = ?",
            (card_id,),
        ).fetchone()
        if live_card is None:
            return {"card_id": card_id, "outcome": outcome, "card_state": "missing"}
        if str(live_card["card_state"] or "") == "route_revoked":
            # Protect newer route_revoked terminal state from late in-flight PATCH receipts;
            # never re-queue patch_unknown/patch_pending or overwrite route_revoked with completed.
            if outcome == "sent":
                conn.execute(
                    """
                    UPDATE assignment_notification_cards
                    SET last_rendered_fingerprint = ?,
                        patch_attempt_count = patch_attempt_count + 1,
                        next_patch_at_ms = NULL,
                        updated_at_ms = ?
                    WHERE card_id = ? AND card_state = 'route_revoked'
                    """,
                    (patched_fp, now_ms, card_id),
                )
            return {
                "card_id": card_id,
                "provider_message_id": message_id,
                "outcome": outcome,
                "card_state": "route_revoked",
                "needs_followup_patch": False,
            }
        live_bound = json.loads(live_card["bound_event_ids_json"])
        live_desired = desired_card_state_for_events(
            account=account,
            currency=live_card["currency"],
            bound_event_ids=live_bound,
            records=live_state.get("records") or {},
        )
        reconciled = reconcile_patch_receipt(
            patched_rendered_fingerprint=patched_fp,
            current_desired_rendered_fingerprint=live_desired["rendered_fingerprint"],
            all_terminal=live_desired["all_terminal"],
            outcome=outcome,
        )
        next_patch_at = (
            now_ms + retry_backoff_ms
            if reconciled["card_state"] in {"patch_pending", "patch_unknown"}
            else None
        )
        conn.execute(
            """
            UPDATE assignment_notification_cards
            SET card_state = ?,
                last_rendered_fingerprint = COALESCE(?, last_rendered_fingerprint),
                desired_rendered_fingerprint = ?,
                patch_attempt_count = patch_attempt_count + 1,
                next_patch_at_ms = ?,
                updated_at_ms = ?
            WHERE card_id = ? AND card_state != 'route_revoked'
            """,
            (
                reconciled["card_state"],
                reconciled["last_rendered_fingerprint"],
                live_desired["rendered_fingerprint"],
                next_patch_at,
                now_ms,
                card_id,
            ),
        )
    return {
        "card_id": card_id,
        "provider_message_id": message_id,
        "outcome": outcome,
        "card_state": reconciled["card_state"],
        "needs_followup_patch": reconciled["needs_followup_patch"],
    }


def sweep_pending_card_patches(
    *,
    account: str,
    patch_fn: Callable[..., Any],
    runtime_root: str | Path | None = None,
    path: str | Path | None = None,
    now_ms: int | None = None,
    retry_backoff_ms: int = _DEFAULT_RETRY_BACKOFF_MS,
    allowed_route_keys: Sequence[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """Independently recover all patch_pending / patch_unknown cards (even when 0 pending reserves remain)."""
    effective_ms = _now_ms(now_ms)
    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)
    with transaction(db_file, persist=False) as conn:
        if conn is None:
            return []
        try:
            rows = conn.execute(
                """
                SELECT card_id FROM assignment_notification_cards
                WHERE account = ?
                  AND card_state IN ('patch_pending', 'patch_unknown')
                  AND provider_message_id IS NOT NULL
                  AND (next_patch_at_ms IS NULL OR next_patch_at_ms <= ?)
                ORDER BY updated_at_ms ASC
                """,
                (str(account or "").strip().lower(), effective_ms),
            ).fetchall()
        except Exception:
            return []
        card_ids = [str(row["card_id"]) for row in rows]

    results: list[dict[str, Any]] = []
    for cid in card_ids:
        res = _patch_one_card(
            db_file=db_file,
            account=account,
            card_id=cid,
            patch_fn=patch_fn,
            now_ms=effective_ms,
            retry_backoff_ms=retry_backoff_ms,
            allowed_route_keys=allowed_route_keys,
        )
        results.append(res)
    return results


def resolve_unknown_delivery(
    *,
    account: str,
    delivery_id: str,
    resolution: str,
    actor: str,
    operation_id: str,
    provider_message_id: str | None = None,
    expected_attempt_count: int | None = None,
    expected_claim_token: str | None = None,
    expected_binding: str | None = None,
    send_lease_ms: int = _DEFAULT_SEND_LEASE_MS,
    reason: str = "",
    runtime_root: str | Path | None = None,
    path: str | Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Controlled admin resolution for a stuck 'unknown' or lease-expired 'send_started' delivery.

    - Active (unexpired) 'send_started' deliveries are rejected so admins cannot race an in-flight send.
    - 'confirm_sent' strictly requires a non-empty provider_message_id and reconciles against the
      immutable delivery-time sent_rendered_fingerprint (never the mutated desired fingerprint),
      queuing patch_pending whenever records changed or sent content cannot be proven identical.
    - 'mark_failed' releases the group for controlled retry without advancing reminder markers.
    - Binds attempt_count + claim_token via conditional CAS so stale previews cannot overwrite newer attempts.
    - Never performs blind resend. Idempotent by operation_id.
    """
    res_norm = str(resolution or "").strip().lower()
    if res_norm not in {"confirm_sent", "mark_failed"}:
        raise ValueError(f"unsupported delivery resolution: {resolution}")
    account_norm = str(account or "").strip().lower()
    dlv_id = str(delivery_id or "").strip()
    op_id = str(operation_id or "").strip()
    if not account_norm or not dlv_id or not op_id:
        raise ValueError("account, delivery_id, and operation_id are required")
    effective_ms = _now_ms(now_ms)
    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)

    with transaction(db_file, persist=True) as conn:
        state = read_state(conn, account_norm)
        if state is None:
            raise ValueError("assignment_reserve_state_not_initialized")
        ops = state.setdefault("operations", {})
        if op_id in ops:
            raw_op = ops[op_id]
            prior = raw_op["receipt"] if isinstance(raw_op, Mapping) and isinstance(raw_op.get("receipt"), Mapping) else raw_op
            return {**dict(prior), "idempotent_replay": True}
        if op_id in (state.get("aborted_operations") or {}):
            raise ValueError(f"operation_aborted_by_recovery:{op_id}")

        if expected_binding is not None and str(expected_binding).strip():
            if str(state.get("binding") or "").strip() != str(expected_binding).strip():
                raise ValueError(
                    f"assignment_binding_mismatch: stored={state.get('binding')} current={expected_binding}"
                )

        row = conn.execute(
            "SELECT * FROM assignment_notification_deliveries WHERE delivery_id = ? AND account = ?",
            (dlv_id, account_norm),
        ).fetchone()
        if row is None:
            raise ValueError(f"assignment_delivery_not_found: {dlv_id}")
        cur_status = str(row["status"] or "")
        if cur_status == "send_started":
            lease_expires_at = int(row["updated_at_ms"] or 0) + int(send_lease_ms)
            if lease_expires_at > effective_ms:
                raise ValueError("assignment_delivery_send_in_progress")
        elif cur_status != "unknown":
            raise ValueError(f"assignment_delivery_not_ambiguous: status={cur_status}")

        cur_attempt = int(row["attempt_count"] or 0)
        cur_token = str(row["claim_token"] or "")
        if expected_attempt_count is not None and cur_attempt != int(expected_attempt_count):
            raise ValueError(
                f"assignment_delivery_claim_stale: expected_attempt={expected_attempt_count} actual={cur_attempt}"
            )
        if expected_claim_token is not None and str(expected_claim_token) != cur_token:
            raise ValueError("assignment_delivery_claim_stale: claim_token_mismatch")

        card_id = str(row["card_id"] or "").strip()
        target_event_ids = json.loads(row["target_event_ids_json"])
        raw_triggers = row["trigger_event_ids_json"]
        trigger_event_ids = json.loads(raw_triggers) if raw_triggers else list(target_event_ids)
        raw_snap = row["sent_records_snapshot_json"]
        sent_snapshot = json.loads(raw_snap) if raw_snap else {}
        sent_fp = str(row["sent_rendered_fingerprint"] or "").strip()
        audit_note = f"resolved:{res_norm}:by={actor}:op={op_id}:{reason}".strip(":")
        card_state = "send_failed"
        resolved_msg_id: str | None = None

        if res_norm == "confirm_sent":
            msg_id = str(provider_message_id or row["provider_message_id"] or "").strip()
            if not msg_id:
                raise ValueError("confirm_sent_requires_provider_message_id")
            resolved_msg_id = msg_id
            cur = conn.execute(
                """
                UPDATE assignment_notification_deliveries
                SET status = 'sent',
                    provider_message_id = ?,
                    lease_expired = 0,
                    next_attempt_at_ms = NULL,
                    last_error = ?,
                    updated_at_ms = ?
                WHERE delivery_id = ?
                  AND account = ?
                  AND attempt_count = ?
                  AND COALESCE(claim_token, '') = ?
                  AND (
                      status = 'unknown'
                      OR (status = 'send_started' AND (updated_at_ms + ?) <= ?)
                  )
                """,
                (
                    msg_id,
                    audit_note,
                    effective_ms,
                    dlv_id,
                    account_norm,
                    cur_attempt,
                    cur_token,
                    int(send_lease_ms),
                    effective_ms,
                ),
            )
            if cur.rowcount != 1:
                raise ValueError("assignment_delivery_claim_stale")
            if card_id:
                live_card = conn.execute(
                    "SELECT card_version, bound_event_ids_json, card_state "
                    "FROM assignment_notification_cards WHERE card_id = ?",
                    (card_id,),
                ).fetchone()
                if live_card is not None:
                    live_bound = json.loads(live_card["bound_event_ids_json"])
                    live_desired = desired_card_state_for_events(
                        account=account_norm,
                        currency=str(row["currency"]),
                        bound_event_ids=live_bound,
                        records=state.get("records") or {},
                    )
                    # Always compare against the immutable delivery-time sent_rendered_fingerprint.
                    # If absent (legacy row), sent_fp="" forces patch_pending so stale external cards are updated.
                    reconciled = reconcile_send_receipt(
                        sent_rendered_fingerprint=sent_fp,
                        current_desired_rendered_fingerprint=live_desired["rendered_fingerprint"],
                        all_terminal=live_desired["all_terminal"],
                        current_card_version=int(live_card["card_version"]),
                        provider_message_id=msg_id,
                        outcome="sent",
                    )
                    card_state = (
                        "route_revoked"
                        if str(live_card["card_state"] or "") == "route_revoked"
                        else reconciled["card_state"]
                    )
                    conn.execute(
                        """
                        UPDATE assignment_notification_cards
                        SET provider_message_id = ?,
                            card_version = ?,
                            card_state = ?,
                            last_rendered_fingerprint = COALESCE(?, last_rendered_fingerprint),
                            desired_rendered_fingerprint = ?,
                            next_patch_at_ms = CASE WHEN ? = 'patch_pending' THEN ? ELSE next_patch_at_ms END,
                            updated_at_ms = ?
                        WHERE card_id = ?
                        """,
                        (
                            msg_id,
                            reconciled["card_version"],
                            card_state,
                            reconciled["last_rendered_fingerprint"],
                            reconciled["desired_rendered_fingerprint"],
                            card_state,
                            effective_ms,
                            effective_ms,
                            card_id,
                        ),
                    )
            _advance_markers_on_sent(
                conn,
                account=account_norm,
                sent_records_snapshot=sent_snapshot,
                target_event_ids=target_event_ids,
                trigger_event_ids=trigger_event_ids,
                trigger_kind=str(row["trigger_kind"]),
                week_bucket=row["week_bucket"],
                now_ms=effective_ms,
            )
            new_status = "sent"
        else:
            cur = conn.execute(
                """
                UPDATE assignment_notification_deliveries
                SET status = 'failed',
                    lease_expired = 0,
                    next_attempt_at_ms = ?,
                    last_error = ?,
                    updated_at_ms = ?
                WHERE delivery_id = ?
                  AND account = ?
                  AND attempt_count = ?
                  AND COALESCE(claim_token, '') = ?
                  AND (
                      status = 'unknown'
                      OR (status = 'send_started' AND (updated_at_ms + ?) <= ?)
                  )
                """,
                (
                    effective_ms,
                    audit_note,
                    effective_ms,
                    dlv_id,
                    account_norm,
                    cur_attempt,
                    cur_token,
                    int(send_lease_ms),
                    effective_ms,
                ),
            )
            if cur.rowcount != 1:
                raise ValueError("assignment_delivery_claim_stale")
            if card_id:
                conn.execute(
                    """
                    UPDATE assignment_notification_cards
                    SET card_state = CASE WHEN card_state = 'route_revoked' THEN 'route_revoked' ELSE 'send_failed' END,
                        updated_at_ms = ?
                    WHERE card_id = ?
                    """,
                    (effective_ms, card_id),
                )
            new_status = "failed"

        receipt = {
            "operation_id": op_id,
            "action": "resolve_delivery",
            "account": account_norm,
            "delivery_id": dlv_id,
            "resolution": res_norm,
            "new_status": new_status,
            "attempt_count": cur_attempt,
            "claim_token": cur_token,
            "provider_message_id": resolved_msg_id,
            "card_id": card_id or None,
            "card_state": card_state,
            "actor": actor,
            "resolved_at_ms": effective_ms,
            "idempotent_replay": False,
        }
        ops[op_id] = {
            "request_hash": canonical_sha256(
                {
                    "action": "resolve_delivery",
                    "account": account_norm,
                    "delivery_id": dlv_id,
                    "resolution": res_norm,
                    "attempt_count": cur_attempt,
                    "claim_token": cur_token,
                }
            ),
            "receipt": dict(receipt),
            "at_ms": effective_ms,
        }
        save_state(conn, account_norm, state)
        return receipt


def _claim_group_delivery(
    conn: Any,
    *,
    acct: str,
    currency: str,
    route_key: str,
    effective_ms: int,
    send_lease_ms: int = _DEFAULT_SEND_LEASE_MS,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Atomically claim one sendable delivery for (acct, currency) inside BEGIN IMMEDIATE."""
    group_key = f"{acct}:{currency}"
    state = read_state(conn, acct)
    if state is None:
        return None, None
    records = state.get("records") or {}
    groups = group_records_by_account_currency(records)
    group_recs = groups.get((acct, currency)) or []
    if not group_recs:
        return None, None

    markers = _read_markers(conn, acct)
    # Transition lease-expired 'send_started' rows to 'unknown' so crashes are explicitly visible
    # and resolvable via resolve_unknown_delivery() without ever blindly resending.
    stale_started = conn.execute(
        """
        SELECT delivery_id, card_id FROM assignment_notification_deliveries
        WHERE group_key = ?
          AND status = 'send_started'
          AND (updated_at_ms + ?) <= ?
        """,
        (group_key, int(send_lease_ms), effective_ms),
    ).fetchall()
    for stale_row in stale_started:
        conn.execute(
            """
            UPDATE assignment_notification_deliveries
            SET status = 'unknown',
                lease_expired = 1,
                last_error = 'send_interrupted_lease_expired',
                updated_at_ms = ?
            WHERE delivery_id = ? AND status = 'send_started'
            """,
            (effective_ms, stale_row["delivery_id"]),
        )
        if stale_row["card_id"]:
            conn.execute(
                """
                UPDATE assignment_notification_cards
                SET card_state = 'send_unknown', updated_at_ms = ?
                WHERE card_id = ? AND card_state = 'sending'
                """,
                (effective_ms, stale_row["card_id"]),
            )

    group_deliveries = conn.execute(
        """
        SELECT * FROM assignment_notification_deliveries
        WHERE group_key = ?
        ORDER BY created_at_ms DESC
        """,
        (group_key,),
    ).fetchall()

    # 1. Hard block if any delivery for this group is unknown or actively in-flight.
    for row in group_deliveries:
        st = str(row["status"] or "")
        if st == "unknown":
            return None, {
                "group_key": group_key,
                "delivery_id": str(row["delivery_id"]),
                "status": "unknown_frozen",
            }
        if st == "send_started":
            return None, {
                "group_key": group_key,
                "delivery_id": str(row["delivery_id"]),
                "status": "send_in_progress",
            }

    plan = plan_notification_triggers(
        account=acct,
        currency=currency,
        group_records=group_recs,
        reminder_markers=markers,
        now_ms=effective_ms,
    )

    # 2. Respect backoff and atomically claim retryable failed delivery with conditional CAS.
    claim_token = uuid4().hex
    attempt_count = 1
    failed_row = next((row for row in group_deliveries if str(row["status"] or "") == "failed"), None)
    if failed_row is not None:
        failed_batch_fp = str(failed_row["batch_state_fingerprint"] or "")
        failed_idem_key = str(failed_row["idempotency_key"] or "")
        # Compare FULL idempotency_key (covering trigger_kind, week_bucket, trigger_event_ids,
        # and batch_state_fingerprint) so changed trigger members or week transitions supersede!
        batch_still_same = plan is not None and str(plan["idempotency_key"]) == failed_idem_key
        next_attempt = failed_row["next_attempt_at_ms"]
        backoff_active = next_attempt is not None and int(next_attempt) > effective_ms

        if batch_still_same:
            if backoff_active:
                return None, {
                    "group_key": group_key,
                    "delivery_id": str(failed_row["delivery_id"]),
                    "card_id": str(failed_row["card_id"] or ""),
                    "status": "retry_backoff_pending",
                    "next_attempt_at_ms": int(next_attempt),
                }
            target_event_ids = json.loads(failed_row["target_event_ids_json"])
            raw_triggers = failed_row["trigger_event_ids_json"]
            trigger_event_ids = json.loads(raw_triggers) if raw_triggers else list(target_event_ids)
            delivery_id = str(failed_row["delivery_id"])
            idempotency_key = str(failed_row["idempotency_key"])
            trigger_kind = str(failed_row["trigger_kind"])
            week_bucket = failed_row["week_bucket"]
            card_id = str(failed_row["card_id"] or f"asgn_card_{uuid4().hex[:16]}")
            batch_state_fp = failed_batch_fp
            attempt_count = int(failed_row["attempt_count"] or 0) + 1
            desired_before = desired_card_state_for_events(
                account=acct,
                currency=currency,
                bound_event_ids=target_event_ids,
                records=records,
            )
            sent_fp = desired_before["rendered_fingerprint"]
            sent_records_snapshot = {
                eid: {
                    "evidence_fingerprint": str(records[eid].get("evidence_fingerprint") or ""),
                    "status": str(records[eid].get("status") or ""),
                }
                for eid in target_event_ids
                if eid in records and isinstance(records[eid], Mapping)
            }
            cur = conn.execute(
                """
                UPDATE assignment_notification_deliveries
                SET status = 'send_started',
                    attempt_count = ?,
                    claim_token = ?,
                    lease_expired = 0,
                    last_error = NULL,
                    sent_records_snapshot_json = ?,
                    sent_rendered_fingerprint = ?,
                    card_id = ?,
                    updated_at_ms = ?
                WHERE delivery_id = ?
                  AND status = 'failed'
                  AND (next_attempt_at_ms IS NULL OR next_attempt_at_ms <= ?)
                """,
                (
                    attempt_count,
                    claim_token,
                    json.dumps(sent_records_snapshot, ensure_ascii=False, sort_keys=True),
                    sent_fp,
                    card_id,
                    effective_ms,
                    delivery_id,
                    effective_ms,
                ),
            )
            if cur.rowcount != 1:
                return None, {
                    "group_key": group_key,
                    "delivery_id": delivery_id,
                    "status": "claim_contended",
                }
        else:
            conn.execute(
                """
                UPDATE assignment_notification_deliveries
                SET status = 'superseded',
                    lease_expired = 0,
                    updated_at_ms = ?
                WHERE delivery_id = ? AND status = 'failed'
                """,
                (effective_ms, failed_row["delivery_id"]),
            )
            failed_row = None

    if failed_row is None:
        if plan is None:
            return None, None
        delivery_id = f"asgn_dlv_{uuid4().hex[:16]}"
        idempotency_key = plan["idempotency_key"]
        trigger_kind = plan["trigger_kind"]
        week_bucket = plan["week_bucket"]
        target_event_ids = list(plan["target_event_ids"])
        trigger_event_ids = list(plan["trigger_event_ids"])
        card_id = f"asgn_card_{uuid4().hex[:16]}"
        batch_state_fp = plan["batch_state_fingerprint"]
        attempt_count = 1

        dup = conn.execute(
            "SELECT delivery_id, status, provider_message_id, card_id, attempt_count, next_attempt_at_ms "
            "FROM assignment_notification_deliveries WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if dup is not None:
            dup_status = str(dup["status"] or "")
            # A confirmed-failed delivery that was previously superseded (e.g. A -> A+B -> A)
            # has provider_message_id IS NULL and was NEVER delivered; atomically reclaim it after backoff.
            if dup_status == "superseded" and not str(dup["provider_message_id"] or "").strip():
                dup_next = dup["next_attempt_at_ms"]
                if dup_next is not None and int(dup_next) > effective_ms:
                    return None, {
                        "group_key": group_key,
                        "delivery_id": str(dup["delivery_id"]),
                        "card_id": str(dup["card_id"] or ""),
                        "status": "retry_backoff_pending",
                        "next_attempt_at_ms": int(dup_next),
                    }
                delivery_id = str(dup["delivery_id"])
                card_id = str(dup["card_id"] or card_id)
                attempt_count = int(dup["attempt_count"] or 0) + 1
                desired_before = desired_card_state_for_events(
                    account=acct,
                    currency=currency,
                    bound_event_ids=target_event_ids,
                    records=records,
                )
                sent_fp = desired_before["rendered_fingerprint"]
                sent_records_snapshot = {
                    eid: {
                        "evidence_fingerprint": str(records[eid].get("evidence_fingerprint") or ""),
                        "status": str(records[eid].get("status") or ""),
                    }
                    for eid in target_event_ids
                    if eid in records and isinstance(records[eid], Mapping)
                }
                cur = conn.execute(
                    """
                    UPDATE assignment_notification_deliveries
                    SET status = 'send_started',
                        route_key = ?,
                        attempt_count = ?,
                        claim_token = ?,
                        lease_expired = 0,
                        last_error = NULL,
                        sent_records_snapshot_json = ?,
                        sent_rendered_fingerprint = ?,
                        card_id = ?,
                        updated_at_ms = ?
                    WHERE delivery_id = ?
                      AND status = 'superseded'
                      AND provider_message_id IS NULL
                    """,
                    (
                        route_key,
                        attempt_count,
                        claim_token,
                        json.dumps(sent_records_snapshot, ensure_ascii=False, sort_keys=True),
                        sent_fp,
                        card_id,
                        effective_ms,
                        delivery_id,
                    ),
                )
                if cur.rowcount != 1:
                    return None, {
                        "group_key": group_key,
                        "delivery_id": delivery_id,
                        "status": "claim_contended",
                    }
            else:
                return None, {
                    "group_key": group_key,
                    "delivery_id": str(dup["delivery_id"]),
                    "status": f"dedup_{dup_status}",
                }
        else:
            desired_before = desired_card_state_for_events(
                account=acct,
                currency=currency,
                bound_event_ids=target_event_ids,
                records=records,
            )
            sent_fp = desired_before["rendered_fingerprint"]
            sent_records_snapshot = {
                eid: {
                    "evidence_fingerprint": str(records[eid].get("evidence_fingerprint") or ""),
                    "status": str(records[eid].get("status") or ""),
                }
                for eid in target_event_ids
                if eid in records and isinstance(records[eid], Mapping)
            }
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO assignment_notification_deliveries (
                    delivery_id, idempotency_key, group_key, account, currency, route_key,
                    trigger_kind, week_bucket, target_event_ids_json, trigger_event_ids_json,
                    sent_records_snapshot_json, sent_rendered_fingerprint, claim_token,
                    batch_state_fingerprint, card_id, status, provider_message_id,
                    attempt_count, next_attempt_at_ms, last_error, created_at_ms, updated_at_ms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'send_started', NULL, 1, NULL, NULL, ?, ?)
                """,
                (
                    delivery_id,
                    idempotency_key,
                    group_key,
                    acct,
                    currency,
                    route_key,
                    trigger_kind,
                    week_bucket,
                    json.dumps(target_event_ids, ensure_ascii=False),
                    json.dumps(trigger_event_ids, ensure_ascii=False),
                    json.dumps(sent_records_snapshot, ensure_ascii=False, sort_keys=True),
                    sent_fp,
                    claim_token,
                    batch_state_fp,
                    card_id,
                    effective_ms,
                    effective_ms,
                ),
            )
            if cur.rowcount != 1:
                return None, {
                    "group_key": group_key,
                    "delivery_id": delivery_id,
                    "status": "claim_contended",
                }

    existing_card = conn.execute(
        "SELECT card_version FROM assignment_notification_cards WHERE card_id = ?",
        (card_id,),
    ).fetchone()
    card_version = int(existing_card["card_version"]) if existing_card is not None else 1
    conn.execute(
        """
        INSERT INTO assignment_notification_cards (
            card_id, account, currency, route_key, provider_message_id, card_version,
            bound_event_ids_json, card_state, last_rendered_fingerprint,
            desired_rendered_fingerprint, patch_attempt_count, next_patch_at_ms, updated_at_ms
        )
        VALUES (?, ?, ?, ?, NULL, ?, ?, 'sending', NULL, ?, 0, NULL, ?)
        ON CONFLICT(card_id) DO UPDATE SET
            route_key = excluded.route_key,
            bound_event_ids_json = excluded.bound_event_ids_json,
            card_state = 'sending',
            desired_rendered_fingerprint = excluded.desired_rendered_fingerprint,
            updated_at_ms = excluded.updated_at_ms
        """,
        (
            card_id,
            acct,
            currency,
            route_key,
            card_version,
            json.dumps(target_event_ids, ensure_ascii=False),
            sent_fp,
            effective_ms,
        ),
    )
    return (
        {
            "group_key": group_key,
            "delivery_id": delivery_id,
            "idempotency_key": idempotency_key,
            "trigger_kind": trigger_kind,
            "week_bucket": week_bucket,
            "target_event_ids": target_event_ids,
            "trigger_event_ids": trigger_event_ids,
            "sent_records_snapshot": sent_records_snapshot,
            "attempt_count": attempt_count,
            "claim_token": claim_token,
            "card_id": card_id,
            "card_version": card_version,
            "desired_before": desired_before,
            "sent_fp": sent_fp,
            "records": records,
        },
        None,
    )


def run_assignment_cash_notifications(
    *,
    account: str,
    binding: str,
    trade_events: Sequence[Mapping[str, Any]],
    send_fn: Callable[..., Any],
    patch_fn: Callable[..., Any],
    ledger_watermark: Mapping[str, Any] | None = None,
    broker_evidence_by_event_id: Mapping[str, Mapping[str, Any]] | None = None,
    route_key: str = "default",
    allowed_route_keys: Sequence[str] | set[str] | None = None,
    runtime_root: str | Path | None = None,
    path: str | Path | None = None,
    now_ms: int | None = None,
    retry_backoff_ms: int = _DEFAULT_RETRY_BACKOFF_MS,
    send_lease_ms: int = _DEFAULT_SEND_LEASE_MS,
    verify_live_watermark_fn: Callable[[], Mapping[str, Any]] | None = None,
    market_day_status_fn: Callable[..., Any] | None = scheduled_market_day_status,
) -> dict[str, Any]:
    """Periodic notification & card-PATCH recovery loop (never called by read-only queries)."""
    effective_ms = _now_ms(now_ms)
    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)
    account_norm = str(account or "").strip().lower()
    effective_allowed_routes = (
        set(allowed_route_keys) if allowed_route_keys is not None else {str(route_key).strip()}
    )

    # Step 1: Reconcile durable reserve state first.
    reserve_summary = observe_assignment_cash_reserves(
        account=account_norm,
        binding=binding,
        trade_events=trade_events,
        ledger_watermark=ledger_watermark,
        broker_evidence_by_event_id=broker_evidence_by_event_id,
        path=db_file,
        persist=True,
        now_ms=effective_ms,
        verify_live_watermark_fn=verify_live_watermark_fn,
        market_day_status_fn=market_day_status_fn,
    )

    if reserve_summary.get("status") != "available":
        return {
            "reserve_summary": reserve_summary,
            "patch_results": [],
            "delivery_results": [],
        }

    # Step 2: ALWAYS sweep pending/unknown card PATCHes for authorized routes even when 0 pending remain!
    patch_results = sweep_pending_card_patches(
        account=account_norm,
        patch_fn=patch_fn,
        path=db_file,
        now_ms=effective_ms,
        retry_backoff_ms=retry_backoff_ms,
        allowed_route_keys=effective_allowed_routes,
    )

    with transaction(db_file, persist=False) as conn:
        state = read_state(conn, account_norm)
    if state is None:
        return {
            "reserve_summary": reserve_summary,
            "patch_results": patch_results,
            "delivery_results": [],
        }

    groups = group_records_by_account_currency(state.get("records") or {})
    delivery_results: list[dict[str, Any]] = []

    for acct, currency in sorted(groups.keys()):
        with transaction(db_file, persist=True) as conn:
            claim, skip = _claim_group_delivery(
                conn,
                acct=acct,
                currency=currency,
                route_key=route_key,
                effective_ms=effective_ms,
                send_lease_ms=send_lease_ms,
            )
        if skip is not None:
            delivery_results.append(skip)
            continue
        if claim is None:
            continue

        group_key = claim["group_key"]
        delivery_id = claim["delivery_id"]
        idempotency_key = claim["idempotency_key"]
        trigger_kind = claim["trigger_kind"]
        week_bucket = claim["week_bucket"]
        target_event_ids = claim["target_event_ids"]
        trigger_event_ids = claim["trigger_event_ids"]
        sent_records_snapshot = claim["sent_records_snapshot"]
        claim_attempt = int(claim["attempt_count"])
        claim_token = str(claim["claim_token"])
        card_id = claim["card_id"]
        card_version = claim["card_version"]
        sent_fp = claim["sent_fp"]

        card_content = render_assignment_card(
            card_id=card_id,
            card_version=card_version,
            account=acct,
            currency=currency,
            desired_state=claim["desired_before"],
            records=claim["records"],
            trigger_kind=trigger_kind,
        )

        # Call external send_fn OUTSIDE SQLite write lock so concurrent confirmations can commit!
        provider_message_id: str | None = None
        last_error: str | None = None
        try:
            send_res = send_fn(
                account=acct,
                currency=currency,
                route_key=route_key,
                card_content=card_content,
                idempotency_key=idempotency_key,
                card_id=card_id,
                rendered_fingerprint=sent_fp,
                trigger_kind=trigger_kind,
            )
            outcome, provider_message_id, last_error = _normalize_send_outcome(send_res)
        except Exception as exc:
            outcome = _classify_transport_exception(exc)
            last_error = f"{type(exc).__name__}:{exc}"

        needs_immediate_patch = False
        reconciled_card_state = "send_failed"
        receipt_superseded = False
        with transaction(db_file, persist=True) as conn:
            next_attempt_at = (effective_ms + retry_backoff_ms) if outcome == "failed" else None
            cur = conn.execute(
                """
                UPDATE assignment_notification_deliveries
                SET status = ?,
                    provider_message_id = COALESCE(?, provider_message_id),
                    lease_expired = 0,
                    next_attempt_at_ms = ?,
                    last_error = ?,
                    updated_at_ms = ?
                WHERE delivery_id = ?
                  AND (
                      status = 'send_started'
                      OR (status = 'unknown' AND lease_expired = 1)
                  )
                  AND attempt_count = ?
                  AND COALESCE(claim_token, '') = ?
                """,
                (
                    outcome,
                    provider_message_id,
                    next_attempt_at,
                    last_error,
                    effective_ms,
                    delivery_id,
                    claim_attempt,
                    claim_token,
                ),
            )
            if cur.rowcount != 1:
                # Lease expired and an admin resolution or newer attempt superseded this claim;
                # never overwrite newer status, card state, or markers with a late receipt.
                receipt_superseded = True
            else:
                live_state = read_state(conn, acct) or state
                live_records = live_state.get("records") or {}
                live_card = conn.execute(
                    "SELECT card_version, bound_event_ids_json, card_state "
                    "FROM assignment_notification_cards WHERE card_id = ?",
                    (card_id,),
                ).fetchone()
                live_version = int(live_card["card_version"]) if live_card is not None else card_version
                live_bound = json.loads(live_card["bound_event_ids_json"]) if live_card is not None else target_event_ids
                live_desired = desired_card_state_for_events(
                    account=acct,
                    currency=currency,
                    bound_event_ids=live_bound,
                    records=live_records,
                )
                reconciled = reconcile_send_receipt(
                    sent_rendered_fingerprint=sent_fp,
                    current_desired_rendered_fingerprint=live_desired["rendered_fingerprint"],
                    all_terminal=live_desired["all_terminal"],
                    current_card_version=live_version,
                    sent_card_version=card_version,
                    provider_message_id=provider_message_id,
                    outcome=outcome,
                )
                reconciled_card_state = (
                    "route_revoked"
                    if (live_card is not None and str(live_card["card_state"] or "") == "route_revoked")
                    else reconciled["card_state"]
                )
                needs_immediate_patch = (
                    bool(reconciled["needs_immediate_patch"])
                    and reconciled_card_state != "route_revoked"
                )
                conn.execute(
                    """
                    UPDATE assignment_notification_cards
                    SET provider_message_id = COALESCE(?, provider_message_id),
                        card_version = ?,
                        card_state = ?,
                        last_rendered_fingerprint = COALESCE(?, last_rendered_fingerprint),
                        desired_rendered_fingerprint = ?,
                        next_patch_at_ms = CASE WHEN ? = 'patch_pending' THEN ? ELSE next_patch_at_ms END,
                        updated_at_ms = ?
                    WHERE card_id = ?
                    """,
                    (
                        reconciled["provider_message_id"],
                        reconciled["card_version"],
                        reconciled_card_state,
                        reconciled["last_rendered_fingerprint"],
                        reconciled["desired_rendered_fingerprint"],
                        reconciled_card_state,
                        effective_ms,
                        effective_ms,
                        card_id,
                    ),
                )
                if outcome == "sent":
                    _advance_markers_on_sent(
                        conn,
                        account=acct,
                        sent_records_snapshot=sent_records_snapshot,
                        target_event_ids=target_event_ids,
                        trigger_event_ids=trigger_event_ids,
                        trigger_kind=trigger_kind,
                        week_bucket=week_bucket,
                        now_ms=effective_ms,
                    )

        if receipt_superseded:
            delivery_results.append(
                {
                    "group_key": group_key,
                    "delivery_id": delivery_id,
                    "card_id": card_id,
                    "trigger_kind": trigger_kind,
                    "outcome": "stale_superseded",
                    "status": "receipt_superseded_stale",
                }
            )
            continue

        followup_patch = None
        if needs_immediate_patch:
            followup_patch = _patch_one_card(
                db_file=db_file,
                account=acct,
                card_id=card_id,
                patch_fn=patch_fn,
                now_ms=effective_ms,
                retry_backoff_ms=retry_backoff_ms,
                allowed_route_keys=effective_allowed_routes,
            )
            reconciled_card_state = followup_patch.get("card_state", reconciled_card_state)

        delivery_results.append(
            {
                "group_key": group_key,
                "delivery_id": delivery_id,
                "card_id": card_id,
                "trigger_kind": trigger_kind,
                "trigger_event_ids": trigger_event_ids,
                "target_event_ids": target_event_ids,
                "week_bucket": week_bucket,
                "outcome": outcome,
                "provider_message_id": provider_message_id,
                "card_state": reconciled_card_state,
                "followup_patch": followup_patch,
            }
        )

    return {
        "reserve_summary": reserve_summary,
        "patch_results": patch_results,
        "delivery_results": delivery_results,
    }


def _build_per_event_broker_evidence(
    facts: Mapping[str, Mapping[str, Any]],
    *,
    gateway: Any,
    account_id: str,
    environment: str,
    controls: Mapping[str, Any] | None = None,
    observed_at_ms: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Collect read-only broker cash flows and isolate evidence strictly per event (date + currency + order)."""
    clearing_dates = sorted(
        {
            str(f.get("expected_settlement_date") or "").strip()
            for f in facts.values()
            if not f.get("is_voided") and f.get("expected_settlement_date")
        }
    )
    if not clearing_dates:
        return {}
    flows_by_day: dict[str, list[dict[str, Any]]] = {}
    errors_by_day: dict[str, list[str]] = {}
    for day in clearing_dates:
        ev = collect_readonly_assignment_evidence(
            gateway=gateway,
            account_id=account_id,
            environment=environment,
            clearing_dates=[day],
            controls=controls,
        )
        flows_by_day[day] = list(ev.get("cash_flows") or [])
        errors_by_day[day] = list(ev.get("errors") or [])

    per_event: dict[str, dict[str, Any]] = {}
    for eid, fact in facts.items():
        if fact.get("is_voided"):
            continue
        day = str(fact.get("expected_settlement_date") or "").strip()
        if not day:
            continue
        ev_ccy = str(fact.get("currency") or "").strip().upper()
        ss = fact.get("stock_settlement_summary") if isinstance(fact.get("stock_settlement_summary"), Mapping) else {}
        ev_order_id = str(ss.get("order_id") or "").strip()

        matched_flows: list[dict[str, Any]] = []
        unattributed_missing_currency = 0
        for row in flows_by_day.get(day) or []:
            row_order = str(row.get("order_id") or "").strip()
            if ev_order_id and row_order and row_order != ev_order_id:
                continue
            row_ccy = normalize_currency(row.get("currency"))
            if not row_ccy:
                # Never attribute a missing-currency cash flow to a specific currency event.
                unattributed_missing_currency += 1
                continue
            if ev_ccy and row_ccy != ev_ccy:
                continue
            matched_flows.append(dict(row))
        day_errors = list(errors_by_day.get(day) or [])
        per_event[eid] = {
            "read_only": True,
            "fetch_status": "error" if day_errors else "ok",
            "clearing_date": day,
            "currency": ev_ccy,
            "evidence_scope": {
                "clearing_date": day,
                "currency": ev_ccy,
                "order_id": ev_order_id,
            },
            **({"evidence_observed_at_ms": int(observed_at_ms)} if observed_at_ms is not None else {}),
            "cash_flow_count": len(matched_flows),
            "cash_flows": matched_flows,
            **({"unattributed_missing_currency_count": unattributed_missing_currency} if unattributed_missing_currency else {}),
            "errors": day_errors,
        }
    return per_event


def _default_readonly_evidence_gateway(
    config: Mapping[str, Any],
    *,
    account: str,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Any | None:
    """Open a short-lived read-only BrokerPortfolioPort when a real host is configured (skip offline test hosts)."""
    from src.application.account_config import resolve_futu_account_ids
    from src.application.broker_identity import (
        infer_futu_broker_settings_offline,
        normalize_broker_environment,
    )
    from src.application.provider_admission import require_broker_portfolio_port

    settings = infer_futu_broker_settings_offline(config, account=account)
    host = str(settings.get("host") or "").strip()
    if not host or host.lower() in {"offline", "offline.invalid"}:
        return None
    raw_port = settings.get("port")
    if raw_port in (None, ""):
        raise ValueError(f"futu evidence gateway requires explicit port for account={account}")
    account_ids = set(resolve_futu_account_ids(config, account=account))
    if len(account_ids) != 1:
        raise ValueError(f"futu evidence gateway requires exactly one physical account_id for account={account}")
    env_norm = normalize_broker_environment(settings.get("trd_env"))
    return require_broker_portfolio_port(
        config,
        account=account,
        broker_id="futu",
        route_binding={"host": host, "port": int(raw_port)},
        eager_ready_account_ids=[next(iter(account_ids))],
        eager_ready_environment=env_norm,
        eager_ready_route={"host": host, "port": int(raw_port)},
        eager_ready_deadline=deadline,
        eager_ready_cancelled=cancelled,
    )


def _resolve_feishu_allowed_route_keys(
    *,
    config: Mapping[str, Any] | None,
    account: str,
    base: Path,
) -> set[str] | None:
    """Resolve currently authorized Feishu route identity keys for an account from runtime config.

    Returns:
    - set[str]: authoritative current allowed Feishu route keys (empty set ONLY when notifications
      are explicitly disabled or routes resolved cleanly with no Feishu route);
    - None: route authorization could not be verified (missing config or transient resolution error),
      meaning callers MUST defer PATCH rather than permanently revoking cards.
    """
    if not isinstance(config, Mapping):
        return None
    from domain.domain.multi_tick import FEISHU_APP_NOTIFICATION_PROVIDER
    from src.application.notification_delivery_route import (
        notifications_enabled,
        resolve_notification_delivery_routes,
    )

    cfg_dict = dict(config)
    if not notifications_enabled(cfg_dict):
        return set()
    try:
        routes = resolve_notification_delivery_routes(
            config=cfg_dict,
            account=str(account or "").strip().lower(),
            base=base,
        )
    except Exception:
        return None
    return {
        str(r.get("identity_key") or r.get("route_id") or "").strip()
        for r in routes
        if r.get("provider") == FEISHU_APP_NOTIFICATION_PROVIDER
        and str(r.get("identity_key") or r.get("route_id") or "").strip()
    }


def build_feishu_assignment_transport(
    *,
    notifications: Mapping[str, Any] | None = None,
    target_open_id: str | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[Callable[..., dict[str, Any]], Callable[..., dict[str, Any]]]:
    """Build Feishu interactive card send_fn and patch_fn reusing canonical credential resolution."""
    from src.application.secret_resolver import resolve_feishu_bot_config
    from src.application.channels.feishu_transport import patch_message, send_message

    bot_cfg = resolve_feishu_bot_config(dict(notifications) if isinstance(notifications, Mapping) else None)
    missing = bot_cfg.credential_missing_fields
    if missing:
        raise ValueError("Feishu bot credentials missing: " + ", ".join(missing))
    receive_id = str(target_open_id or bot_cfg.user_open_id or "").strip()
    if not receive_id:
        raise ValueError("Feishu bot recipient open_id is required")

    def _send(**kwargs: Any) -> dict[str, Any]:
        return send_message(
            app_id=bot_cfg.app_id,
            app_secret=bot_cfg.app_secret,
            open_id=receive_id,
            msg_type="interactive",
            content=dict(kwargs["card_content"]),
            uuid=str(kwargs.get("idempotency_key") or "")[:50] or None,
            deadline=deadline,
            cancelled=cancelled,
        )

    def _patch(**kwargs: Any) -> dict[str, Any]:
        return patch_message(
            app_id=bot_cfg.app_id,
            app_secret=bot_cfg.app_secret,
            message_id=str(kwargs["message_id"]),
            content=dict(kwargs["content"]),
            deadline=deadline,
            cancelled=cancelled,
        )

    return _send, _patch


def dispatch_assignment_cash_notifications_for_account(
    *,
    base: Path,
    config: Mapping[str, Any],
    account: str,
    no_send: bool = False,
    send_fn: Callable[..., Any] | None = None,
    patch_fn: Callable[..., Any] | None = None,
    evidence_gateway: Any | None = None,
    evidence_gateway_factory: Callable[..., Any] | None = _default_readonly_evidence_gateway,
    runtime_root: str | Path | None = None,
    data_config: str | Path | None = None,
    config_path: str | Path | None = None,
    now_ms: int | None = None,
    retry_backoff_ms: int = _DEFAULT_RETRY_BACKOFF_MS,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Scheduled per-account entry point binding ledger watermark, isolated read-only broker evidence, and Feishu delivery."""
    from domain.domain.multi_tick import FEISHU_APP_NOTIFICATION_PROVIDER
    from src.application.account_config import resolve_account_type, resolve_futu_account_ids
    from src.application.broker_identity import infer_futu_broker_settings_offline as infer_futu_portfolio_settings
    from src.application.ledger.api import (
        read_coherent_ledger_assignment_snapshot,
        resolve_position_ledger_sqlite_path,
    )
    from src.application.notification_delivery_route import (
        notifications_enabled,
        resolve_notification_delivery_routes,
    )
    from src.application.runtime_paths import resolve_runtime_root

    account_norm = str(account or "").strip().lower()
    if no_send:
        return {"account": account_norm, "status": "skipped", "reason": "no_send"}
    if not notifications_enabled(dict(config)):
        return {"account": account_norm, "status": "skipped", "reason": "notifications_disabled"}
    if resolve_account_type(dict(config), account=account_norm) == "longbridge":
        return {"account": account_norm, "status": "skipped", "reason": "longbridge_exempt"}

    effective_root = (
        Path(runtime_root).resolve()
        if runtime_root is not None
        else resolve_runtime_root(repo_root=base).runtime_root
    )
    ids = resolve_futu_account_ids(config, account=account_norm)
    if len(ids) != 1:
        return {"account": account_norm, "status": "unavailable", "reason": "futu_account_binding_missing"}
    settings = infer_futu_portfolio_settings(config, account=account_norm)
    trd_env = str(settings.get("trd_env") or "REAL").strip().upper()
    binding = f"futu:{trd_env}:{ids[0]}"

    sqlite_path = resolve_position_ledger_sqlite_path(
        base=base,
        cfg=dict(config),
        data_config=data_config,
        config_path=config_path,
        runtime_root=effective_root,
    )
    if not Path(sqlite_path).is_file():
        return {"account": account_norm, "status": "unavailable", "reason": "ledger_sqlite_missing"}

    coherent = read_coherent_ledger_assignment_snapshot(
        sqlite_path,
        account=account_norm,
        as_of_ms=now_ms,
        use_writer_lock=False,
    )
    if not coherent.get("trusted"):
        return {
            "account": account_norm,
            "status": "unavailable",
            "reason": f"ledger_untrusted:{coherent.get('snapshot_status') or coherent.get('error') or 'unknown'}",
        }

    trade_events = list(coherent["trade_events"])
    watermark = dict(coherent["ledger_watermark"])

    # Determine strictly which events actually need live read-only broker evidence (pending or conflict
    # after authoritative ledger reconciliation, including confirmed records whose ledger facts changed).
    # Already confirmed / historical_exempt / ownership-reassigned records NEVER query historical dates!
    effective_ms_for_preview = _now_ms(now_ms)
    with transaction(database_path(effective_root), persist=False) as ro_conn:
        existing_reserve_state = read_state(ro_conn, account_norm)
    tracked_ids = (
        set((existing_reserve_state.get("records") or {}).keys())
        if isinstance(existing_reserve_state, Mapping)
        else set()
    )
    facts = extract_short_put_assignment_facts(
        trade_events,
        account=account_norm,
        binding=binding,
        tracked_event_ids=tracked_ids,
        market_day_status_fn=scheduled_market_day_status,
    )
    projected_preview = reconcile_assignment_reserves(
        existing_reserve_state,
        facts,
        account=account_norm,
        binding=binding,
        now_ms=effective_ms_for_preview,
        ledger_watermark=watermark,
        persist=False,
    )
    projected_records = projected_preview.get("records") or {}
    facts_needing_evidence = {
        eid: fact
        for eid, fact in facts.items()
        if not fact.get("is_voided")
        and not fact.get("authoritative_ownership_excluded")
        and fact.get("expected_settlement_date")
        and str((projected_records.get(eid) or {}).get("status") or "") in {"pending", "conflict"}
    }

    broker_evidence_by_event_id: dict[str, dict[str, Any]] | None = None
    evidence_fetch_status = (
        "skipped_no_pending_or_conflict"
        if not facts_needing_evidence
        else "skipped_no_active_settlement"
    )
    evidence_fetch_error: str | None = None
    active_gateway = evidence_gateway if facts_needing_evidence else None
    owned_gateway = False
    if active_gateway is None and facts_needing_evidence:
        if evidence_gateway_factory is None:
            evidence_fetch_status = "skipped_no_factory"
        else:
            try:
                active_gateway = evidence_gateway_factory(
                    config,
                    account=account_norm,
                    deadline=deadline,
                    cancelled=cancelled,
                )
                owned_gateway = active_gateway is not None
                if active_gateway is None:
                    evidence_fetch_status = "skipped_offline_host"
            except Exception as exc:
                active_gateway = None
                evidence_fetch_status = "error"
                evidence_fetch_error = f"{type(exc).__name__}:{exc}"
    if active_gateway is not None and facts_needing_evidence:
        controls = (
            {"deadline": deadline, "cancelled": cancelled}
            if deadline is not None or cancelled is not None
            else None
        )
        try:
            broker_evidence_by_event_id = _build_per_event_broker_evidence(
                facts_needing_evidence,
                gateway=active_gateway,
                account_id=str(ids[0]),
                environment=trd_env,
                controls=controls,
                observed_at_ms=effective_ms_for_preview,
            )
            all_ev_errors = [
                str(err)
                for ev in broker_evidence_by_event_id.values()
                for err in (ev.get("errors") or [])
                if str(err).strip()
            ]
            if all_ev_errors:
                ok_count = sum(
                    1
                    for ev in broker_evidence_by_event_id.values()
                    if ev.get("fetch_status") == "ok"
                )
                evidence_fetch_status = "partial_error" if ok_count > 0 else "error"
                evidence_fetch_error = "; ".join(dict.fromkeys(all_ev_errors))
            else:
                evidence_fetch_status = "ok"
        except Exception as exc:
            evidence_fetch_status = "error"
            evidence_fetch_error = f"{type(exc).__name__}:{exc}"
        finally:
            if owned_gateway and hasattr(active_gateway, "close"):
                try:
                    active_gateway.close()
                except Exception:
                    pass

    def _verify_live_watermark() -> Mapping[str, Any]:
        refreshed = read_coherent_ledger_assignment_snapshot(
            sqlite_path,
            account=account_norm,
            use_writer_lock=False,
        )
        return dict(refreshed["ledger_watermark"])

    effective_send = send_fn
    effective_patch = patch_fn
    route_key = "default"
    allowed_route_keys: list[str] | None = None
    if effective_send is None or effective_patch is None:
        route_error: str | None = None
        try:
            routes = resolve_notification_delivery_routes(
                config=dict(config),
                account=account_norm,
                base=base,
            )
        except Exception as exc:
            routes = []
            route_error = str(exc)
        feishu_routes = [
            r for r in routes if r.get("provider") == FEISHU_APP_NOTIFICATION_PROVIDER
        ]
        if not feishu_routes:
            # Even without a Feishu delivery route (or if another provider's route is unproven),
            # persist the durable reserve baseline & ledger sync!
            reserve_summary = observe_assignment_cash_reserves(
                account=account_norm,
                binding=binding,
                trade_events=trade_events,
                ledger_watermark=watermark,
                broker_evidence_by_event_id=broker_evidence_by_event_id,
                runtime_root=effective_root,
                persist=True,
                now_ms=now_ms,
                verify_live_watermark_fn=_verify_live_watermark,
            )
            reserve_ok = reserve_summary.get("status") == "available"
            return {
                "account": account_norm,
                "status": "synced_no_route" if reserve_ok else "unavailable",
                "reason": (
                    "no_feishu_notification_route"
                    if reserve_ok
                    else str(reserve_summary.get("reason") or "assignment_reserve_unavailable")
                ),
                **({"route_status": "no_feishu_notification_route"} if not reserve_ok else {}),
                **({"route_error": route_error} if route_error else {}),
                "evidence_fetch_status": evidence_fetch_status,
                **({"evidence_fetch_error": evidence_fetch_error} if evidence_fetch_error else {}),
                "reserve_summary": reserve_summary,
                "patch_results": [],
                "delivery_results": [],
            }
        feishu_route = feishu_routes[0]
        route_key = str(feishu_route.get("identity_key") or feishu_route.get("route_id") or "feishu")
        allowed_route_keys = [
            str(r.get("identity_key") or r.get("route_id") or "").strip()
            for r in feishu_routes
            if str(r.get("identity_key") or r.get("route_id") or "").strip()
        ]
        built_send, built_patch = build_feishu_assignment_transport(
            notifications=feishu_route.get("notifications"),
            target_open_id=(
                str(feishu_route.get("target") or "").strip()
                if (feishu_route.get("notifications") or {}).get("_explicit_route_target") is True
                else None
            ),
            deadline=deadline,
            cancelled=cancelled,
        )
        effective_send = effective_send or built_send
        effective_patch = effective_patch or built_patch

    result = run_assignment_cash_notifications(
        account=account_norm,
        binding=binding,
        trade_events=trade_events,
        send_fn=effective_send,
        patch_fn=effective_patch,
        ledger_watermark=watermark,
        broker_evidence_by_event_id=broker_evidence_by_event_id,
        route_key=route_key,
        allowed_route_keys=allowed_route_keys,
        runtime_root=effective_root,
        now_ms=now_ms,
        retry_backoff_ms=retry_backoff_ms,
        verify_live_watermark_fn=_verify_live_watermark,
    )
    reserve_ok = (result.get("reserve_summary") or {}).get("status") == "available"
    return {
        "account": account_norm,
        "status": "ok" if reserve_ok else "unavailable",
        **(
            {"reason": (result.get("reserve_summary") or {}).get("reason")}
            if not reserve_ok and (result.get("reserve_summary") or {}).get("reason")
            else {}
        ),
        "evidence_fetch_status": evidence_fetch_status,
        **({"evidence_fetch_error": evidence_fetch_error} if evidence_fetch_error else {}),
        **result,
    }


def handle_assignment_card_callback(
    *,
    callback_value: Mapping[str, Any],
    sender_id: str,
    allowed_senders: str | None,
    operation_id: str,
    channel: str = "feishu",
    operation_policy: InboundOperationPolicy | None = None,
    config: Mapping[str, Any] | None = None,
    config_key: str | None = None,
    config_path: str | Path | None = None,
    data_config: str | Path | None = None,
    expected_binding: str | None = None,
    ledger_trade_events: Sequence[Mapping[str, Any]] | None = None,
    ledger_trusted: bool = True,
    allowed_route_keys: Sequence[str] | set[str] | None = None,
    patch_fn: Callable[..., Any] | None = None,
    runtime_root: str | Path | None = None,
    path: str | Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Validate admin write policy, authoritative card account, current physical binding & trusted ledger facts."""
    try:
        enforce_trade_write_allowed(
            channel=channel,
            sender_id=sender_id,
            policy=operation_policy,
        )
    except AgentToolError as exc:
        raise PermissionError(f"{exc.code}: {exc.message}") from exc

    if allowed_senders is not None:
        decision = check_sender_allowed(
            channel=channel,
            sender_id=sender_id,
            allowed_senders=allowed_senders,
        )
        if not decision.allowed:
            raise PermissionError(f"sender_not_authorized: {sender_id}")

    effective_ms = _now_ms(now_ms)
    db_file = Path(path).resolve() if path is not None else database_path(runtime_root)
    card_id = str(callback_value.get("card_id") or "").strip()

    # Always resolve the authoritative account from the persisted card row first (never trust missing payload account).
    with transaction(db_file, persist=False) as conn:
        card_row = read_card_row(conn, card_id)
        if card_row is None:
            raise ValueError("assignment_card_not_found")
        card_account = str(card_row["account"]).strip().lower()
        payload_account = str(callback_value.get("account") or "").strip().lower()
        if payload_account and payload_account != card_account:
            raise ValueError(
                f"assignment_card_account_mismatch: card={card_account} payload={payload_account}"
            )
        stored_state = read_state(conn, card_account)
        is_existing_op = bool(
            stored_state is not None
            and str(operation_id or "").strip() in (stored_state.get("operations") or {})
        )

    resolved_binding = expected_binding
    resolved_events = ledger_trade_events
    resolved_trusted = ledger_trusted
    if not is_existing_op:
        if not resolved_trusted:
            raise ValueError("assignment_ledger_untrusted")
        if (resolved_binding is None or resolved_events is None) and (
            config is not None or config_path is not None or config_key is not None or data_config is not None
        ):
            live_binding, live_events, live_trusted, _ = load_live_assignment_write_context(
                account=card_account,
                config=config,
                config_key=config_key,
                config_path=config_path,
                data_config=data_config,
                runtime_root=runtime_root,
            )
            if resolved_binding is None:
                resolved_binding = live_binding
            if resolved_events is None:
                resolved_events = live_events
                resolved_trusted = live_trusted

    receipt = execute_card_action(
        card_id=card_id,
        card_version=int(callback_value.get("card_version") or 0),
        action=str(callback_value.get("action") or ""),
        event_ids=list(callback_value.get("event_ids") or []),
        expected_versions=dict(callback_value.get("expected_versions") or {}),
        expected_evidence_fingerprints=dict(callback_value.get("expected_evidence_fingerprints") or {}),
        expected_rounds=dict(callback_value.get("expected_rounds") or {}),
        expected_account=card_account,
        expected_binding=resolved_binding,
        ledger_trade_events=resolved_events,
        ledger_trusted=resolved_trusted,
        require_live_verification=True,
        actor=sender_id,
        operation_id=operation_id,
        note=str(callback_value.get("note") or ""),
        path=db_file,
        now_ms=effective_ms,
    )

    effective_allowed_routes: set[str] | None = (
        {str(r).strip() for r in allowed_route_keys if str(r).strip()}
        if allowed_route_keys is not None
        else None
    )
    if effective_allowed_routes is None and (
        config is not None or config_path is not None or config_key is not None
    ):
        resolved_cfg: Mapping[str, Any] | None = config
        if resolved_cfg is None:
            try:
                from src.application.agent_tool_config import load_runtime_config

                _, resolved_cfg = load_runtime_config(
                    config_key=config_key or "us",
                    config_path=str(config_path) if config_path else None,
                )
            except Exception:
                resolved_cfg = None
        route_base = (
            Path(runtime_root).resolve()
            if runtime_root is not None
            else Path(__file__).resolve().parents[2]
        )
        effective_allowed_routes = _resolve_feishu_allowed_route_keys(
            config=resolved_cfg,
            account=card_account,
            base=route_base,
        )

    patch_results: list[dict[str, Any]] = []
    if patch_fn is not None and not receipt.get("idempotent_replay"):
        for cid in receipt.get("queued_patch_card_ids") or []:
            if effective_allowed_routes is None:
                # Never PATCH a card without verified current route authorization; leave it
                # queued in patch_pending for the route-validated periodic sweep.
                patch_results.append(
                    {
                        "card_id": cid,
                        "outcome": "deferred",
                        "reason": "route_authorization_unverified",
                    }
                )
                continue
            patch_results.append(
                _patch_one_card(
                    db_file=db_file,
                    account=str(receipt["account"]),
                    card_id=cid,
                    patch_fn=patch_fn,
                    now_ms=effective_ms,
                    allowed_route_keys=effective_allowed_routes,
                )
            )
    return {**receipt, "patch_results": patch_results}


__all__ = [
    "build_feishu_assignment_transport",
    "dispatch_assignment_cash_notifications_for_account",
    "handle_assignment_card_callback",
    "list_unknown_deliveries",
    "render_assignment_card",
    "resolve_unknown_delivery",
    "run_assignment_cash_notifications",
    "sweep_pending_card_patches",
]
