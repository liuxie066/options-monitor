from __future__ import annotations

import sqlite3
from typing import Any

from src.application.agent_tool_contracts import mask_path
from src.application.bot.control.audit import InboundAuditStore, default_audit_db_path
from src.application.bot.control.operation_store import InboundOperationStore
from src.application.bot.control.renderer import render_pending_operations
from src.application.operation_timeline import (
    OPERATION_TIMELINE_SCHEMA_VERSION,
    _clip,
    _filters,
    _scope_text,
    audit_row_summary as _audit_row_summary,
    collect_operation_timeline as _collect_operation_timeline,
    format_operation_timeline,
)


def collect_pending_operations(
    *,
    audit_db: str | None = None,
    channel: str | None = None,
    sender_id: str | None = None,
    conversation_id: str | None = None,
    operation_types: list[str] | tuple[str, ...] | None = None,
    include_expired: bool = False,
    limit: int = 20,
) -> dict[str, Any]:
    store = InboundOperationStore(audit_db)
    types = {str(item).strip() for item in (operation_types or []) if str(item).strip()}
    operations = store.list_pending_operations(
        channel=channel,
        sender_id=sender_id,
        conversation_id=conversation_id,
        operation_types=types,
        include_expired=include_expired,
        limit=limit,
    )
    filters = _filters(
        channel=channel,
        sender_id=sender_id,
        conversation_id=conversation_id,
        operation_types=sorted(types),
        include_expired=include_expired,
        limit=limit,
    )
    return {
        "audit_db": mask_path(store.path),
        "filters": filters,
        "pending_count": len(operations),
        "pending_operations": operations,
        "response_text": format_pending_operations(operations, filters=filters),
    }


def collect_operation_timeline(
    *,
    audit_db: str | None = None,
    channel: str | None = None,
    sender_id: str | None = None,
    conversation_id: str | None = None,
    operation_id: str | None = None,
    operation_types: list[str] | tuple[str, ...] | None = None,
    statuses: list[str] | tuple[str, ...] | None = None,
    limit: int = 10,
    audit_scan_limit: int | None = None,
) -> dict[str, Any]:
    return _collect_operation_timeline(
        audit_db=audit_db,
        channel=channel,
        sender_id=sender_id,
        conversation_id=conversation_id,
        operation_id=operation_id,
        operation_types=operation_types,
        statuses=statuses,
        limit=limit,
        audit_scan_limit=audit_scan_limit,
        sqlite_module=sqlite3,
        default_path_fn=default_audit_db_path,
    )


def collect_recent_audit(
    *,
    audit_db: str | None = None,
    channel: str | None = None,
    sender_id: str | None = None,
    conversation_id: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    store = InboundAuditStore(audit_db)
    rows = [
        _audit_row_summary(row)
        for row in store.list_recent(
            channel=channel,
            sender_id=sender_id,
            conversation_id=conversation_id,
            limit=limit,
        )
    ]
    filters = _filters(
        channel=channel,
        sender_id=sender_id,
        conversation_id=conversation_id,
        limit=limit,
    )
    return {
        "audit_db": mask_path(store.path),
        "filters": filters,
        "audit_count": len(rows),
        "audit_rows": rows,
        "response_text": format_recent_audit(rows, filters=filters),
    }


def format_pending_operations(operations: list[dict[str, Any]], *, filters: dict[str, Any]) -> str:
    scope = _scope_text(filters)
    if not operations:
        return f"Inbound pending：0 条\nscope：{scope}\n没有待确认操作。"
    rendered = render_pending_operations(operations)
    return f"Inbound pending：{len(operations)} 条\nscope：{scope}\n{rendered}"


def format_recent_audit(rows: list[dict[str, Any]], *, filters: dict[str, Any]) -> str:
    scope = _scope_text(filters)
    if not rows:
        return f"Inbound audit recent：0 条\nscope：{scope}\n没有匹配的 inbound 审计记录。"
    lines = [f"Inbound audit recent：{len(rows)} 条", f"scope：{scope}"]
    for row in rows:
        ok = "ok" if row.get("result_ok") is True else "failed"
        head = (
            f"- {row.get('created_at') or '-'} "
            f"{ok} "
            f"{row.get('decision') or '-'} "
            f"{row.get('intent_name') or '-'} "
            f"sender={row.get('channel') or '-'}:{row.get('sender_id') or '-'} "
            f"message={row.get('message_id') or '-'}"
        )
        lines.append(head)
        raw_text = str(row.get("raw_text") or "").strip()
        if raw_text:
            lines.append(f"  text: {_clip(raw_text, 160)}")
        response_text = str(row.get("response_text") or "").strip()
        if response_text:
            lines.append(f"  reply: {_clip(response_text, 180)}")
        error_code = str(row.get("error_code") or "").strip()
        if error_code:
            lines.append(f"  error: {error_code}")
        bot = row.get("bot") if isinstance(row.get("bot"), dict) else {}
        if bot:
            parts = [f"{key}={value}" for key, value in bot.items() if value]
            if parts:
                lines.append("  bot: " + " ".join(parts))
        bot_events = row.get("bot_events") if isinstance(row.get("bot_events"), dict) else {}
        failures = bot_events.get("failure_reasons") if isinstance(bot_events.get("failure_reasons"), list) else []
        if failures:
            lines.append("  bot_events: failures=" + ",".join(str(item) for item in failures if str(item).strip()))
        duplicate_count = int(row.get("duplicate_count") or 0)
        if duplicate_count:
            lines.append(f"  duplicates: {duplicate_count}")
    return "\n".join(lines)


__all__ = [
    "OPERATION_TIMELINE_SCHEMA_VERSION",
    "collect_operation_timeline",
    "collect_pending_operations",
    "collect_recent_audit",
    "format_operation_timeline",
    "format_pending_operations",
    "format_recent_audit",
]
