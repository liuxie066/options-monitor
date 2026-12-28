"""Bot control two-stage command handler for Short Put assignment cash reserves."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.application.agent_tool_contracts import AgentToolError, build_response, mask_path
from src.application.assignment_cash_notification import (
    _DEFAULT_SEND_LEASE_MS,
    list_unknown_deliveries,
    resolve_unknown_delivery,
)
from src.application.assignment_cash_reserve import (
    create_action_preview,
    database_path,
    execute_action_preview,
    fence_or_read_operation_in_reserve_store,
    read_state,
    transaction,
    verify_assignment_write_preconditions,
)
from src.application.assignment_cash_reserve_bridge import load_live_assignment_write_context
from src.application.bot.control.contracts import BotInboundRequest, ControlCommand
from src.application.bot.control.operation_lifecycle import (
    build_cancelled_operation_response,
    build_previewed_operation_response,
    confirm_previewed_operation_or_raise,
    resolve_pending_operation_or_raise,
)
from src.application.bot.control.operation_policy import enforce_trade_write_allowed
from src.application.bot.control.operation_signature import verify_operation_signature
from src.application.bot.control.operation_store import InboundOperationStore


_OPERATION_TYPE = "assignment_reserve"
_OPERATION_TYPES = frozenset({_OPERATION_TYPE})
_TOOL_NAME = "inbound.assignment_reserve"
_IN_PROGRESS_CONFIRM_LEASE_SECONDS = 60.0


def _candidate_hint(action: str, candidates: Any) -> str:
    rows = candidates if isinstance(candidates, list) else []
    ids = [str(row.get("operation_id") or "") for row in rows if isinstance(row, dict) and row.get("operation_id")]
    verb = "confirm" if action == "确认" else "cancel"
    if ids:
        return f"示例：/{verb} assignment-reserve {ids[0]}"
    return f"示例：/{verb} assignment-reserve <operation_id>"


def _resolve_operation(
    *,
    operation_id: str | None,
    request: BotInboundRequest,
    store: InboundOperationStore,
    allow_expired: bool,
    action: str,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    return resolve_pending_operation_or_raise(
        operation_id=operation_id,
        request=request,
        store=store,
        operation_types=_OPERATION_TYPES,
        allow_expired=allow_expired,
        action=action,
        subject="指派预留预览",
        expired_message="该指派预留预览已过期，请重新生成预览。",
        expired_hint="请重新发送 /assignment-reserve <账户> preview-confirm|preview-undo|preview-recover <event_id>。",
        none_hint="请先发送 /assignment-reserve <账户> preview-confirm|preview-undo|preview-recover <event_id>。",
        wrong_family_message="该 operation_id 不是指派扣款预留预览，请使用对应类型的确认/取消命令。",
        not_found_message="未找到对应的指派预留预览。",
        not_found_hint="发送 /pending 查看当前对话的待确认预览。",
        candidate_hint=_candidate_hint,
    )


def _render_list(
    account: str,
    state: dict[str, Any] | None,
    unknown_deliveries: list[dict[str, Any]] | None = None,
) -> str:
    lines: list[str] = []
    if state is None:
        lines.append(f"{account} 账户尚无已持久化的指派扣款预留记录。")
    else:
        records = state.get("records") or {}
        actionable = [
            rec for rec in records.values()
            if isinstance(rec, dict) and rec.get("status") in {"pending", "conflict"}
        ]
        if not actionable:
            lines.append(f"{account} 账户当前无待核销或冲突的指派扣款预留。")
        else:
            lines.append(f"指派扣款预留｜{account}（共 {len(actionable)} 条）")
            for rec in sorted(actionable, key=lambda r: str(r.get("assignment_event_id") or "")):
                fee_note = "费用未知" if rec.get("fee_status") != "known" else f"已知费用 {rec.get('known_fee')}"
                lines.append(
                    f"- {rec['assignment_event_id']} | {rec.get('symbol')} {rec.get('expiration_ymd')} "
                    f"Put {rec.get('strike')}×{rec.get('contracts')} | {rec.get('currency')} {rec.get('reserved_amount')} ({fee_note}) "
                    f"| 状态 {rec.get('status')} v{rec.get('state_version')}"
                )
    if unknown_deliveries:
        lines.append("")
        lines.append(f"未明/阻塞通知投递（需核实后人工收口，共 {len(unknown_deliveries)} 条）：")
        for dlv in unknown_deliveries:
            lines.append(
                f"- {dlv['delivery_id']} | {dlv.get('group_key')} | 状态 {dlv.get('status')} "
                f"| 错误 {dlv.get('last_error') or '-'}"
            )
            lines.append(
                f"  ↳ /assignment-reserve {account} preview-resolve-delivery {dlv['delivery_id']} confirm-sent|mark-failed [message_id]"
            )
    return "\n".join(lines)


def _render_preview(operation: dict[str, Any]) -> str:
    preview = operation.get("preview") or {}
    action = str(preview.get("action") or "")
    if action == "resolve_delivery":
        res_label = "确认已送达" if preview.get("resolution") == "confirm_sent" else "标记未送达并允许重试"
        lines = [
            f"指派通知未明投递裁决预览｜{preview.get('account')}｜动作：{res_label}",
            f"- delivery_id: {preview.get('delivery_id')} | 原状态: {preview.get('current_status')}",
        ]
        if preview.get("provider_message_id"):
            lines.append(f"- provider_message_id: {preview['provider_message_id']}")
        lines.append(f"确认：/confirm assignment-reserve {operation['operation_id']}")
        lines.append(f"取消：/cancel assignment-reserve {operation['operation_id']}")
        lines.append(f"有效期至：{operation.get('expires_at')}")
        return "\n".join(lines)

    targets_list = preview.get("targets") or []
    is_dismiss_reassigned = action == "recover_to_pending" and any(
        isinstance(t, dict) and t.get("conflict_kind") == "ownership_reassigned"
        for t in targets_list
    )
    action_label = (
        "确认已转外户并解除本户预留"
        if is_dismiss_reassigned
        else {
            "confirm": "核销释放指派预留",
            "undo": "撤销核销恢复预留",
            "recover_to_pending": "恢复冲突为待确认",
            "restore_exempt": "恢复历史豁免为待确认",
        }.get(action, action)
    )
    lines = [f"指派预留预览｜{preview.get('account')}｜动作：{action_label}"]
    for item in targets_list:
        extra_parts: list[str] = []
        if (
            item.get("conflict_kind") == "post_confirm_fact_change"
            and item.get("proposed_reserved_amount") is not None
        ):
            prop_ccy = item.get("proposed_currency") or item.get("currency")
            fee_desc = ""
            if item.get("proposed_fee_status") or item.get("proposed_known_fee") is not None:
                fee_desc = (
                    f"（费用状态 {item.get('proposed_fee_status') or '-'}"
                    + (
                        f"，费用 {item.get('proposed_known_fee')}"
                        if item.get("proposed_known_fee") is not None
                        else ""
                    )
                    + "）"
                )
            extra_parts.append(f"拟恢复 {prop_ccy} {item.get('proposed_reserved_amount')}{fee_desc}")
        if item.get("ownership_exclusion_reason"):
            extra_parts.append(f"归属原因 {item.get('ownership_exclusion_reason')}")
        extra = (" | " + " | ".join(extra_parts)) if extra_parts else ""
        lines.append(
            f"- {item['assignment_event_id']} | {item.get('symbol')} | "
            f"{item.get('currency')} {item.get('reserved_amount')} | 状态 {item.get('status')} v{item.get('state_version')}{extra}"
        )
    lines.append(f"确认：/confirm assignment-reserve {operation['operation_id']}")
    lines.append(f"取消：/cancel assignment-reserve {operation['operation_id']}")
    lines.append(f"有效期至：{operation.get('expires_at')}")
    return "\n".join(lines)


def _live_context_for_request(
    *,
    account: str,
    config_key: str | None,
    config_path: str | None,
    runtime_root: str | Path | None = None,
) -> tuple[str, list[dict[str, Any]] | None, bool, Path]:
    try:
        binding, live_events, ledger_trusted, resolved_root = load_live_assignment_write_context(
            account=account,
            config_key=config_key or "us",
            config_path=config_path,
            runtime_root=runtime_root,
        )
    except Exception as exc:
        raise AgentToolError(code="CONFIG_ERROR", message=f"账户 {account} 富途配置或账本不可用：{exc}") from exc
    if not binding:
        raise AgentToolError(code="CONFIG_ERROR", message=f"账户 {account} 缺少唯一富途物理账户配置。")
    return binding, live_events, ledger_trusted, resolved_root


def _extract_committed_receipt(raw_op: Any) -> dict[str, Any] | None:
    """Unwrap the persisted business receipt from state['operations'][op_id]."""
    if not isinstance(raw_op, dict):
        return None
    inner = raw_op.get("receipt")
    if isinstance(inner, dict):
        return dict(inner)
    return dict(raw_op)


def _confirmed_age_seconds(existing: dict[str, Any], *, now_utc: datetime | None = None) -> float | None:
    raw = str(existing.get("confirmed_at") or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        now = now_utc or datetime.now(timezone.utc)
        return (now - parsed.astimezone(timezone.utc)).total_seconds()
    except ValueError:
        return None


def _recover_or_replay_operation(
    *,
    operation_id: str,
    request: BotInboundRequest,
    conversation_id: str,
    store: InboundOperationStore,
    in_progress_lease_seconds: float = _IN_PROGRESS_CONFIRM_LEASE_SECONDS,
) -> dict[str, Any] | None:
    """Handle exact idempotent replay for 'applied' and safe crash-recovery reconciliation for 'confirmed'.

    - Unwraps the true business receipt (never the outer storage wrapper).
    - Never fails an active in-flight execution within its execution lease; returns in-progress CONFLICT.
    - Reconciles committed business receipts even if an older store record was marked 'failed'.
    """
    existing = store.get(operation_id)
    if (
        existing is None
        or existing.get("operation_type") != _OPERATION_TYPE
        or existing.get("channel") != request.channel
        or existing.get("sender_id") != request.sender_id
        or existing.get("conversation_id") != conversation_id
    ):
        return None
    status = str(existing.get("status") or "")
    if status == "applied":
        verify_operation_signature(existing)
        prior_result = existing.get("result") if isinstance(existing.get("result"), dict) else {}
        return build_response(
            tool_name=_TOOL_NAME,
            ok=True,
            data={
                "operation_id": operation_id,
                "operation_type": _OPERATION_TYPE,
                "status": "applied",
                "idempotent_replay": True,
                "result": prior_result,
                "response_text": f"该指派预留操作已完成（幂等重放）：{operation_id}。",
            },
            meta={"audit_db": mask_path(store.path)},
        )
    if status in {"confirmed", "failed"}:
        verify_operation_signature(existing)
        payload = existing.get("payload") if isinstance(existing.get("payload"), dict) else {}
        account = str(payload.get("account") or "").strip().lower()
        rt_raw = payload.get("runtime_root")
        committed_receipt: dict[str, Any] | None = None
        if account and rt_raw:
            with transaction(database_path(Path(str(rt_raw))), persist=False) as conn:
                stored_state = read_state(conn, account)
                if isinstance(stored_state, dict):
                    committed_receipt = _extract_committed_receipt(
                        (stored_state.get("operations") or {}).get(operation_id)
                    )
        if committed_receipt is not None:
            replayed_receipt = {**committed_receipt, "idempotent_replay": True}
            store.mark_applied(
                operation_id,
                result=replayed_receipt,
                expected_payload_hash=existing["payload_hash"],
                expected_statuses=(status,),
            )
            return build_response(
                tool_name=_TOOL_NAME,
                ok=True,
                data={
                    "operation_id": operation_id,
                    "operation_type": _OPERATION_TYPE,
                    "status": "applied",
                    "idempotent_replay": True,
                    "recovered_from_confirmed": True,
                    "result": replayed_receipt,
                    "response_text": f"已对账补齐该指派预留操作回执（幂等恢复）：{operation_id}。",
                },
                meta={"audit_db": mask_path(store.path)},
            )
        if status == "failed":
            return None
        age_sec = _confirmed_age_seconds(existing)
        if age_sec is None or age_sec < float(in_progress_lease_seconds):
            raise AgentToolError(
                code="CONFLICT",
                message="该指派预留操作正在执行中，请稍后重试或查询最新状态。",
                details={"operation_id": operation_id, "status": "confirmed", "in_progress": True},
            )
        # Before declaring an expired 'confirmed' operation failed, atomically fence it inside
        # assignment_cash_reserves.sqlite3 (BEGIN IMMEDIATE). If the first executor committed
        # first, we immediately reconcile and return the committed receipt; if our fence wins,
        # the late first executor is strictly prevented from ever mutating reserves.
        if account and rt_raw:
            fence_outcome, fenced_receipt = fence_or_read_operation_in_reserve_store(
                account=account,
                operation_id=operation_id,
                preview_id=(str(payload.get("preview_id") or "").strip() or None),
                runtime_root=Path(str(rt_raw)),
            )
            if fence_outcome == "committed" and fenced_receipt is not None:
                replayed_receipt = {**fenced_receipt, "idempotent_replay": True}
                store.mark_applied(
                    operation_id,
                    result=replayed_receipt,
                    expected_payload_hash=existing["payload_hash"],
                    expected_statuses=("confirmed",),
                )
                return build_response(
                    tool_name=_TOOL_NAME,
                    ok=True,
                    data={
                        "operation_id": operation_id,
                        "operation_type": _OPERATION_TYPE,
                        "status": "applied",
                        "idempotent_replay": True,
                        "recovered_from_confirmed": True,
                        "result": replayed_receipt,
                        "response_text": f"已对账补齐该指派预留操作回执（幂等恢复）：{operation_id}。",
                    },
                    meta={"audit_db": mask_path(store.path)},
                )
        marked_failed = store.mark_failed(
            operation_id,
            result={"operation_id": operation_id, "status": "failed", "error": "interrupted_before_commit"},
            expected_statuses=("confirmed",),
        )
        if not marked_failed:
            refreshed = store.get(operation_id)
            if refreshed is not None and str(refreshed.get("status") or "") == "applied":
                prior_result = refreshed.get("result") if isinstance(refreshed.get("result"), dict) else {}
                return build_response(
                    tool_name=_TOOL_NAME,
                    ok=True,
                    data={
                        "operation_id": operation_id,
                        "operation_type": _OPERATION_TYPE,
                        "status": "applied",
                        "idempotent_replay": True,
                        "result": prior_result,
                        "response_text": f"该指派预留操作已完成（幂等重放）：{operation_id}。",
                    },
                    meta={"audit_db": mask_path(store.path)},
                )
        raise AgentToolError(
            code="CONFLICT",
            message="该指派预留确认在业务提交前中断且未写入状态库，已标记失败，请重新生成预览。",
            details={"operation_id": operation_id, "status": "failed"},
        )
    return None


def handle_assignment_reserve_operation(
    intent: ControlCommand,
    request: BotInboundRequest,
    *,
    command_id: str,
    store: InboundOperationStore,
) -> dict[str, Any]:
    if intent.intent_name == "assignment_reserve_list":
        account = str(intent.arguments.get("account") or "").strip().lower()
        if not account:
            raise AgentToolError(code="INPUT_ERROR", message="缺少账户名。")
        _, _, _, runtime_root = _live_context_for_request(
            account=account,
            config_key=request.config_key,
            config_path=request.config_path,
            runtime_root=(request.reply_context or {}).get("runtime_root"),
        )
        with transaction(database_path(runtime_root), persist=False) as conn:
            state = read_state(conn, account)
            unknown_dlvs = list_unknown_deliveries(conn, account)
        return build_response(
            tool_name=_TOOL_NAME,
            ok=True,
            data={
                "account": account,
                "state": state,
                "unknown_deliveries": unknown_dlvs,
                "response_text": _render_list(account, state, unknown_dlvs),
            },
        )

    policy = enforce_trade_write_allowed(channel=request.channel, sender_id=request.sender_id)
    conversation_id = str(request.conversation_id or "").strip()
    if not conversation_id or conversation_id != request.conversation_id:
        raise AgentToolError(code="PERMISSION_DENIED", message="指派预留写操作需要可信且完整的当前对话身份。")

    if intent.intent_name == "assignment_reserve_preview":
        account = str(intent.arguments.get("account") or "").strip().lower()
        action = str(intent.arguments.get("action") or "").strip().lower()
        binding, live_events, ledger_trusted, runtime_root = _live_context_for_request(
            account=account,
            config_key=request.config_key,
            config_path=request.config_path,
            runtime_root=(request.reply_context or {}).get("runtime_root"),
        )

        if action == "resolve_delivery":
            delivery_id = str(intent.arguments.get("delivery_id") or "").strip()
            resolution = str(intent.arguments.get("resolution") or "").strip().lower()
            provider_message_id = str(intent.arguments.get("provider_message_id") or "").strip() or None
            if resolution == "confirm_sent" and not provider_message_id:
                raise AgentToolError(
                    code="INPUT_ERROR",
                    message="confirm-sent 必须提供飞书 message_id。",
                )
            now_epoch_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            with transaction(database_path(runtime_root), persist=False) as conn:
                if conn is None:
                    raise AgentToolError(code="INPUT_ERROR", message="指派预留状态库尚未初始化。")
                row = conn.execute(
                    "SELECT delivery_id, group_key, status, attempt_count, claim_token, updated_at_ms "
                    "FROM assignment_notification_deliveries "
                    "WHERE delivery_id = ? AND account = ?",
                    (delivery_id, account),
                ).fetchone()
            if row is None:
                raise AgentToolError(code="INPUT_ERROR", message=f"未找到可裁决的未明投递记录：{delivery_id}")
            cur_st = str(row["status"] or "")
            if cur_st == "send_started":
                if (int(row["updated_at_ms"] or 0) + int(_DEFAULT_SEND_LEASE_MS)) > now_epoch_ms:
                    raise AgentToolError(
                        code="CONFLICT",
                        message=f"该投递仍在发送租约窗口内，暂不可人工裁决：{delivery_id}",
                    )
            elif cur_st != "unknown":
                raise AgentToolError(code="INPUT_ERROR", message=f"未找到可裁决的未明投递记录：{delivery_id}")
            attempt_count = int(row["attempt_count"] or 0)
            claim_token = str(row["claim_token"] or "")
            preview = {
                "account": account,
                "binding": binding,
                "action": "resolve_delivery",
                "delivery_id": delivery_id,
                "group_key": str(row["group_key"]),
                "current_status": cur_st,
                "expected_attempt_count": attempt_count,
                "expected_claim_token": claim_token,
                "resolution": resolution,
                "provider_message_id": provider_message_id,
            }
            payload = {
                "operation_type": _OPERATION_TYPE,
                "account": account,
                "binding": binding,
                "action": "resolve_delivery",
                "delivery_id": delivery_id,
                "expected_attempt_count": attempt_count,
                "expected_claim_token": claim_token,
                "resolution": resolution,
                "provider_message_id": provider_message_id,
                "runtime_root": str(runtime_root),
                "config_key": request.config_key,
                "config_path": request.config_path,
            }
            return build_previewed_operation_response(
                tool_name=_TOOL_NAME,
                operation_id=command_id,
                command_id=command_id,
                request=request,
                store=store,
                payload=payload,
                preview=preview,
                ttl_seconds=policy.confirm_ttl_seconds,
                response_text=_render_preview,
            )

        event_ids = list(intent.arguments.get("event_ids") or [])
        try:
            with transaction(database_path(runtime_root), persist=False) as conn:
                stored = read_state(conn, account)
            if stored is None:
                raise ValueError("assignment_reserve_state_not_initialized")
            verify_assignment_write_preconditions(
                account=account,
                binding=str(stored.get("binding") or ""),
                action=action,
                event_ids=event_ids,
                stored_records=stored.get("records") or {},
                expected_binding=binding,
                ledger_trade_events=live_events,
                ledger_trusted=ledger_trusted,
                require_live_verification=True,
            )
            preview = create_action_preview(
                account=account,
                binding=binding,
                action=action,
                event_ids=event_ids,
                channel=request.channel,
                sender_id=request.sender_id,
                conversation_id=conversation_id,
                runtime_root=runtime_root,
                ttl_sec=policy.confirm_ttl_seconds,
            )
        except ValueError as exc:
            raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
        payload = {
            "operation_type": _OPERATION_TYPE,
            "account": account,
            "binding": binding,
            "action": action,
            "preview_id": preview["preview_id"],
            "runtime_root": str(runtime_root),
            "event_ids": event_ids,
            "config_key": request.config_key,
            "config_path": request.config_path,
        }
        return build_previewed_operation_response(
            tool_name=_TOOL_NAME,
            operation_id=command_id,
            command_id=command_id,
            request=request,
            store=store,
            payload=payload,
            preview=preview,
            ttl_seconds=policy.confirm_ttl_seconds,
            response_text=_render_preview,
        )

    raw_operation_id = str(intent.arguments.get("operation_id") or "").strip() or None

    if intent.intent_name == "assignment_reserve_cancel":
        operation_id, operation, operation_resolution = _resolve_operation(
            operation_id=raw_operation_id,
            request=request,
            store=store,
            allow_expired=True,
            action="取消",
        )
        return build_cancelled_operation_response(
            tool_name=_TOOL_NAME,
            operation_id=operation_id,
            operation=operation,
            operation_resolution=operation_resolution,
            store=store,
            response_text=f"已取消本次指派扣款预留操作预览。\ncommand_id: {operation_id}",
        )

    if intent.intent_name != "assignment_reserve_confirm":
        raise AgentToolError(code="INPUT_ERROR", message=f"unsupported assignment reserve intent: {intent.intent_name}")

    if raw_operation_id:
        recovered = _recover_or_replay_operation(
            operation_id=raw_operation_id,
            request=request,
            conversation_id=conversation_id,
            store=store,
        )
        if recovered is not None:
            return recovered

    operation_id, operation, operation_resolution = _resolve_operation(
        operation_id=raw_operation_id,
        request=request,
        store=store,
        allow_expired=False,
        action="确认",
    )
    pre_payload = operation.get("payload") if isinstance(operation.get("payload"), dict) else {}
    account = str(pre_payload.get("account") or "").strip().lower()
    action = str(pre_payload.get("action") or "").strip().lower()
    rt_path = Path(str(pre_payload["runtime_root"]))

    # Perform live config/ledger evidence read BEFORE mutating operation status from previewed -> confirmed,
    # so transient config/ledger failures never strand the preview in an unretryable 'confirmed' state.
    live_binding, live_events, ledger_trusted, _ = _live_context_for_request(
        account=account,
        config_key=pre_payload.get("config_key") or request.config_key,
        config_path=pre_payload.get("config_path") or request.config_path,
        runtime_root=rt_path,
    )

    confirmed = confirm_previewed_operation_or_raise(
        operation_id=operation_id,
        operation=operation,
        operation_resolution=operation_resolution,
        store=store,
        subject="指派预留预览",
        expired_message="该指派预留预览已过期，请重新生成预览。",
        expired_hint="请重新发送 /assignment-reserve 预览命令。",
        hash_mismatch_message="指派预留预览内容校验失败，请重新生成预览。",
    )
    payload = confirmed.payload

    try:
        if action == "resolve_delivery":
            receipt = resolve_unknown_delivery(
                account=account,
                delivery_id=str(payload["delivery_id"]),
                resolution=str(payload["resolution"]),
                actor=request.sender_id,
                operation_id=operation_id,
                provider_message_id=payload.get("provider_message_id"),
                expected_attempt_count=payload.get("expected_attempt_count"),
                expected_claim_token=payload.get("expected_claim_token"),
                expected_binding=live_binding,
                runtime_root=rt_path,
            )
            response_text = (
                f"已裁决未明投递：{payload['delivery_id']} -> {receipt['new_status']}（账户 {account}）。"
            )
        else:
            receipt = execute_action_preview(
                preview_id=str(payload["preview_id"]),
                actor=request.sender_id,
                channel=request.channel,
                sender_id=request.sender_id,
                conversation_id=conversation_id,
                operation_id=operation_id,
                expected_binding=live_binding,
                ledger_trade_events=live_events,
                ledger_trusted=ledger_trusted,
                require_live_verification=True,
                runtime_root=rt_path,
            )
            effective_action = str(receipt.get("action") or payload["action"])
            if effective_action == "dismiss_reassigned":
                dismissed_ids = list(receipt.get("dismissed_reassigned_event_ids") or [])
                count = len(dismissed_ids) or len(payload["event_ids"])
                response_text = (
                    f"已解除外户指派预留（dismiss_reassigned，账户 {account}，{count} 笔）。"
                )
            elif effective_action == "recover_to_pending":
                recovered_ids = list(receipt.get("recovered_event_ids") or [])
                count = len(recovered_ids) or len(payload["event_ids"])
                response_text = (
                    f"已恢复冲突指派预留为待确认（recover_to_pending，账户 {account}，{count} 笔）。"
                )
            else:
                response_text = (
                    f"已执行指派预留操作：{effective_action}（账户 {account}，{len(payload['event_ids'])} 笔）。"
                )
    except ValueError as exc:
        store.mark_failed(
            operation_id,
            result={"operation_id": operation_id, "status": "failed", "error": str(exc)},
            expected_statuses=("confirmed",),
        )
        raise AgentToolError(code="CONFLICT", message=f"指派预留操作未能执行：{exc}") from exc
    except Exception as exc:
        store.mark_failed(
            operation_id,
            result={"operation_id": operation_id, "status": "failed", "error": f"{type(exc).__name__}:{exc}"},
            expected_statuses=("confirmed",),
        )
        raise AgentToolError(code="INTERNAL_ERROR", message=f"指派预留操作执行异常：{exc}") from exc

    applied = store.mark_applied(
        operation_id,
        result=receipt,
        expected_payload_hash=confirmed.payload_hash,
        expected_statuses=("confirmed",),
    )
    if not applied:
        refreshed = store.get(operation_id)
        if refreshed is None or str(refreshed.get("status") or "") != "applied":
            raise AgentToolError(
                code="INTERNAL_ERROR",
                message=f"指派预留业务已提交但操作审计状态更新冲突：{operation_id}",
            )
    return build_response(
        tool_name=_TOOL_NAME,
        ok=True,
        data={
            "operation_id": operation_id,
            **confirmed.operation_resolution,
            "operation_type": _OPERATION_TYPE,
            "status": "applied",
            "result": receipt,
            "response_text": response_text,
        },
        meta={"audit_db": mask_path(store.path)},
    )


__all__ = ["handle_assignment_reserve_operation"]
