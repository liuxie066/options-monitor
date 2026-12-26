from __future__ import annotations

from typing import Any

from src.application.bot.control.contracts import BotTurnResult
from src.application.operation_timeline import (
    bot_events_from_response_data,
    bot_trace_from_response_data,
)


def with_bot_turn_result(response: dict[str, Any], *, route: str) -> dict[str, Any]:
    meta = dict(response.get("meta") or {}) if isinstance(response.get("meta"), dict) else {}
    bot_config = dict(meta.get("bot", meta.get("assistant")) or {}) if isinstance(meta.get("bot", meta.get("assistant")), dict) else {}
    turn_result = bot_turn_result_from_response(response, route=route)
    bot_config["turn_result"] = turn_result.public_payload()
    meta["bot"] = bot_config
    return {**response, "meta": meta}


def bot_turn_result_from_response_payload(response: dict[str, Any]) -> BotTurnResult:
    meta = response.get("meta") if isinstance(response.get("meta"), dict) else {}
    return bot_turn_result_from_response(
        response,
        route=str((meta.get("bot", meta.get("assistant")) if isinstance(meta.get("bot", meta.get("assistant")), dict) else {}).get("route") or ""),
    )


def bot_turn_result_from_response(
    response: dict[str, Any],
    *,
    route: str,
) -> BotTurnResult:
    data = response.get("data") if isinstance(response.get("data"), dict) else {}
    meta = response.get("meta") if isinstance(response.get("meta"), dict) else {}
    trace = {"route": route}
    bot_trace = bot_trace_from_response_data(data)
    if bot_trace:
        trace["bot"] = bot_trace
    bot_events = bot_events_from_response_data(data)
    if bot_events:
        trace["bot_events"] = bot_events
    return BotTurnResult(
        response_text=str(data.get("response_text") or ""),
        render_route=_turn_render_route(response=response, route=route, data=data),
        ok=bool(response.get("ok", False)),
        status=str(data.get("status") or ("ok" if bool(response.get("ok", False)) else "error")),
        tool_name=str(response.get("tool_name") or "bot.handle"),
        error=response.get("error") if isinstance(response.get("error"), dict) else None,
        permission_request=data.get("permission_request") if isinstance(data.get("permission_request"), dict) else None,
        operation_id=_turn_identifier(data, "operation_id", "resolved_operation_id"),
        command_id=_turn_identifier(data, "command_id"),
        trace=trace,
        data=dict(data),
        meta=dict(meta),
    )


def _turn_render_route(*, response: dict[str, Any], route: str, data: dict[str, Any]) -> str:
    if not bool(response.get("ok", False)):
        return "error"
    if isinstance(data.get("permission_request"), dict):
        return "preview_request"
    status = str(data.get("status") or "").strip()
    if status in {"needs_user_input", "clarify", "clarification"}:
        return "clarification"
    return route or "unknown"


def _turn_identifier(data: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = str(data.get(key) or "").strip()
        if value:
            return value
    return None
