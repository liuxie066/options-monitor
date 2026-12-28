from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, cast

from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.analysis_routing import classify_sensitive_routing
from src.application.bot.control.contracts import BotInboundRequest
from src.application.bot.control.policy import check_sender_allowed, require_inbound_channel
from src.application.payload_helpers import as_dict as _dict
from src.application.payload_helpers import first_text as _first_text

ExecuteToolFn = Callable[[str, dict[str, Any]], dict[str, Any]]


def prepare_feishu_ack_target(
    payload: dict[str, Any],
    *,
    allowed_senders: str | None,
    bot_config_path: str | None = None,
) -> dict[str, Any]:
    """Return a side-effect-free target for a best-effort Feishu ACK."""

    require_inbound_channel("feishu", bot_config_path)
    event_type = _extract_event_type(payload)
    if event_type != "im.message.receive_v1":
        return {"ready": False, "reason": "unsupported_event"}

    try:
        request = feishu_payload_to_inbound_request(payload)
    except AgentToolError:
        return {"ready": False, "reason": "invalid_message"}

    message_id = str(request.message_id or "").strip()
    if not message_id:
        return {"ready": False, "reason": "invalid_message"}

    decision = check_sender_allowed(
        channel="feishu",
        sender_id=request.sender_id,
        allowed_senders=allowed_senders,
    )
    if not decision.allowed:
        return {
            "ready": False,
            "reason": "permission_denied",
            "sender_decision": decision.public_payload(),
        }
    return {
        "ready": True,
        "reason": "accepted_sender",
        "message_id": message_id,
        "sender_decision": decision.public_payload(),
    }


def prepare_feishu_analysis_control(
    payload: dict[str, Any], *, allowed_senders: str | None, config_key: str | None,
    config_path: str | None, audit_db: str | None, received_monotonic: float,
    bot_config_path: str | None = None,
) -> dict[str, Any] | None:
    from src.application.analysis_routing import analysis_control_replacement
    from src.application.bot.control.audit import InboundAuditStore
    from src.application.bot.channel_facade import cancel_channel_analysis

    require_inbound_channel("feishu", bot_config_path)
    if _extract_event_type(payload) != "im.message.receive_v1":
        return None
    try:
        request = feishu_payload_to_inbound_request(payload, config_key=config_key,
            config_path=config_path, audit_db=audit_db, bot_config_path=bot_config_path,
            received_monotonic=received_monotonic)
    except AgentToolError:
        return None
    if (
        request.chat_kind != "private"
        or request.origin != "direct_text"
        or not request.native_message_id
        or not request.native_text
    ):
        return None
    if analysis_control_replacement(request.native_text) is None:
        return None
    decision = check_sender_allowed(channel="feishu", sender_id=request.sender_id, allowed_senders=allowed_senders)
    if not decision.allowed:
        raise AgentToolError(code="PERMISSION_DENIED", message="analysis control sender is not authorized")
    if time.monotonic() >= received_monotonic + 180:
        raise AgentToolError(code="BUDGET_EXHAUSTED", message="analysis control deadline exceeded")
    return cancel_channel_analysis(request=request,
        audit_store=InboundAuditStore(audit_db, deadline_monotonic=received_monotonic + 180))


def handle_feishu_payload(
    payload: dict[str, Any],
    *,
    config_key: str | None = None,
    config_path: str | None = None,
    audit_db: str | None = None,
    execute_tool_fn: ExecuteToolFn | None = None,
    allowed_senders: str | None = None,
    bot_settings: Any | None = None,
    bot_config_path: str | None = None,
    bot_reply_options: dict[str, Any] | None = None,
    received_monotonic: float | None = None,
    analysis_runner: Any | None = None,
    stop_event: Any | None = None,
) -> dict[str, Any]:
    try:
        require_inbound_channel("feishu", bot_config_path)
    except AgentToolError as exc:
        from src.application.agent_tool_contracts import build_error_payload
        return build_response(tool_name="inbound.feishu", ok=False, error=build_error_payload(exc))
    received_monotonic = time.monotonic() if received_monotonic is None else received_monotonic
    event_type = _extract_event_type(payload)
    if event_type == "card.action.trigger":
        return _handle_feishu_card_action_trigger(
            payload,
            allowed_senders=allowed_senders,
            config_key=config_key,
            config_path=config_path,
            bot_reply_options=bot_reply_options,
        )
    if event_type and event_type != "im.message.receive_v1":
        return build_response(
            tool_name="inbound.feishu",
            ok=True,
            data={
                "kind": "ignored_event",
                "event_type": event_type,
                "reason": "unsupported_event_type",
            },
        )

    request = feishu_payload_to_inbound_request(
        payload,
        config_key=config_key,
        config_path=config_path,
        audit_db=audit_db,
        bot_config_path=bot_config_path,
        received_monotonic=received_monotonic,
        bot_reply_options=bot_reply_options,
    )
    kwargs: dict[str, Any] = {"allowed_senders": allowed_senders}
    if execute_tool_fn is not None:
        kwargs["execute_tool_fn"] = execute_tool_fn
    if analysis_runner is not None:
        kwargs["analysis_runner"] = analysis_runner
    if stop_event is not None:
        kwargs["stop_event"] = stop_event
    settings = bot_settings or _bot_settings(
        config_key=config_key,
        config_path=config_path,
        bot_config_path=bot_config_path,
    )
    from src.application.bot.control.runtime import handle_bot_turn

    kwargs["settings"] = settings
    turn = handle_bot_turn(request, **kwargs)
    inbound_result = turn.public_payload()
    return build_response(
        tool_name="inbound.feishu",
        ok=turn.ok,
        data={
            "kind": "message",
            "event_type": event_type,
            "request": request.public_payload(),
            "response_text": turn.response_text,
            "inbound_result": inbound_result,
        },
        error=turn.error if not turn.ok else None,
        meta=dict(turn.meta or {}),
    )


def _bot_settings(
    *,
    config_key: str | None,
    config_path: str | None,
    bot_config_path: str | None = None,
) -> Any:
    from src.application.bot.control.settings import BotSettings
    from src.application.bot.control.config_loader import load_bot_config

    del config_key, config_path
    bot_explicit = bool(bot_config_path is not None and str(bot_config_path).strip())
    bot_path, bot_cfg = load_bot_config(config_path=bot_config_path, missing_ok=not bot_explicit)
    del bot_path
    if bot_cfg:
        configured = BotSettings.from_runtime_config(bot_cfg)
        return BotSettings(
            enabled=configured.enabled,
            context_window_messages=configured.context_window_messages,
            default_market_scope=configured.default_market_scope,
            llm=configured.llm,
        )

    return BotSettings()


def feishu_payload_to_inbound_request(
    payload: dict[str, Any],
    *,
    config_key: str | None = None,
    config_path: str | None = None,
    audit_db: str | None = None,
    bot_config_path: str | None = None,
    bot_reply_options: dict[str, Any] | None = None,
    received_monotonic: float | None = None,
) -> BotInboundRequest:
    received_monotonic = time.monotonic() if received_monotonic is None else received_monotonic
    event = _dict(payload.get("event"))
    message = _dict(event.get("message"))
    sender = _dict(event.get("sender"))
    sender_ids = _dict(sender.get("sender_id"))

    sender_id = _first_text(
        sender_ids.get("open_id"),
        sender_ids.get("user_id"),
        sender_ids.get("union_id"),
        sender.get("open_id"),
        sender.get("user_id"),
        sender.get("union_id"),
    )
    if not sender_id:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="failed to extract Feishu sender id",
        )
    native_sender_id = _extract_native_sender_id(sender, sender_ids)

    raw_message_id = _strict_native_str(message.get("message_id"))
    message_id = _first_text(
        raw_message_id,
        _dict(payload.get("header")).get("event_id"),
        payload.get("uuid"),
    )
    chat_id = _first_text(message.get("chat_id"), _dict(message.get("chat")).get("chat_id"))
    text = _extract_message_text(message)
    if not text:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="failed to extract Feishu text message",
            hint="Only Feishu text messages are supported by the thin inbound adapter.",
        )

    event_type = _extract_event_type(payload)
    strict_event_type = _strict_native_str(_dict(payload.get("header")).get("event_type"))
    chat_kind = _extract_chat_kind(message, chat_id=chat_id, sender_id=native_sender_id)
    origin, native_text = _extract_native_text_and_origin(
        message,
        event_type=strict_event_type,
        raw_message_id=raw_message_id,
    )
    payload_sensitivity = classify_sensitive_routing(
        text=text,
        native_text=native_text,
        raw_payload=payload,
    )

    safe_reply_context = {
        key: value
        for key, value in dict(bot_reply_options or {}).items()
        if not callable(value) and key not in {"patch_fn", "operation_policy"}
    }
    return BotInboundRequest(
        text=text,
        reply_context=safe_reply_context,
        received_monotonic=received_monotonic,
        sender_id=sender_id,
        channel="feishu",
        message_id=message_id,
        conversation_id=f"feishu:{chat_id}:{sender_id}" if chat_id else None,
        config_key=config_key,
        config_path=config_path,
        audit_db=audit_db,
        bot_config_path=bot_config_path,
        chat_kind=chat_kind,
        native_text=native_text,
        native_message_id=raw_message_id,
        origin=origin,
        payload_sensitivity=payload_sensitivity,
    )


def _strict_native_str(value: Any) -> str | None:
    if isinstance(value, str) and value and value == value.strip():
        return value
    return None


def _extract_native_sender_id(sender: dict[str, Any], sender_ids: dict[str, Any]) -> str | None:
    raw_sender_ids = sender.get("sender_id")
    if raw_sender_ids is not None and not isinstance(raw_sender_ids, dict):
        return None
    for candidate in (
        sender_ids.get("open_id"),
        sender_ids.get("user_id"),
        sender_ids.get("union_id"),
        sender.get("open_id"),
        sender.get("user_id"),
        sender.get("union_id"),
    ):
        if candidate is None:
            continue
        if isinstance(candidate, str):
            if not candidate.strip():
                continue
            return _strict_native_str(candidate)
        return None
    return None


def _extract_event_type(payload: dict[str, Any]) -> str | None:
    header = _dict(payload.get("header"))
    return _first_text(header.get("event_type"), _dict(payload.get("event")).get("type"))


_FEISHU_NON_DIRECT_KEYS = (
    "parent_id",
    "root_id",
    "upper_message_id",
    "quote",
    "quoted_message",
    "forward",
    "forwarded_from",
    "history",
    "card",
)
_FEISHU_AT_RE = re.compile(r"<at\b", flags=re.IGNORECASE)


def _extract_chat_kind(message: dict[str, Any], *, chat_id: str | None, sender_id: str | None) -> Any:
    raw_chat_type = message.get("chat_type")
    if not isinstance(raw_chat_type, str):
        return "unknown"
    if raw_chat_type == "p2p":
        native_chat_id = _strict_native_str(message.get("chat_id"))
        return "private" if (native_chat_id and chat_id and sender_id) else "unknown"
    if raw_chat_type in {"group", "topic_group"}:
        return "group"
    return "unknown"


def _extract_native_text_and_origin(
    message: dict[str, Any],
    *,
    event_type: str | None,
    raw_message_id: str | None,
) -> tuple[Any, str | None]:
    if event_type != "im.message.receive_v1":
        return "unknown", None
    raw_message_type = message.get("message_type")
    if not isinstance(raw_message_type, str) or not raw_message_type:
        return "unknown", None
    if raw_message_type != "text":
        return "other", None
    if any(bool(message.get(key)) for key in _FEISHU_NON_DIRECT_KEYS):
        return "other", None

    content = message.get("content")
    if isinstance(content, str):
        parsed = _parse_json_object(content)
        if parsed is None:
            return "unknown", None
    elif isinstance(content, dict):
        parsed = content
    else:
        return "unknown", None

    if set(parsed.keys()) != {"text"}:
        return "other", None
    raw_text = parsed.get("text")
    if not isinstance(raw_text, str) or not raw_text:
        return "unknown", None

    mentions = message.get("mentions")
    if (mentions is not None and mentions != []) or _FEISHU_AT_RE.search(raw_text):
        return "other", raw_text
    if not raw_message_id:
        return "unknown", raw_text
    return "direct_text", raw_text


def _extract_message_text(message: dict[str, Any]) -> str | None:
    message_type = str(message.get("message_type") or "").strip().lower()
    if message_type and message_type != "text":
        return None
    content = message.get("content")
    if isinstance(content, str):
        parsed = _parse_json_object(content)
        if parsed is not None:
            text = _first_text(parsed.get("text"), parsed.get("content"))
        else:
            text = content
    elif isinstance(content, dict):
        text = _first_text(content.get("text"), content.get("content"))
    else:
        text = _first_text(message.get("text"))
    return _clean_text(text)


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else None


def _clean_text(text: str | None) -> str | None:
    value = str(text or "").strip()
    if not value:
        return None
    value = re.sub(r"<at\b[^>]*>.*?</at>", "", value, flags=re.IGNORECASE | re.DOTALL)
    value = re.sub(r"\s+", " ", value).strip()
    return value or None


def _handle_feishu_card_action_trigger(
    payload: dict[str, Any],
    *,
    allowed_senders: str | None,
    config_key: str | None = None,
    config_path: str | None = None,
    bot_reply_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Handle Feishu interactive card callbacks for OM assignment cash reserves."""
    from src.application.agent_tool_contracts import build_error_payload
    from src.application.assignment_cash_notification import handle_assignment_card_callback

    event = _dict(payload.get("event"))
    header = _dict(payload.get("header"))
    operator = _dict(event.get("operator"))
    sender_id = _first_text(
        operator.get("open_id"),
        operator.get("user_id"),
        operator.get("union_id"),
    )
    if not sender_id:
        return build_response(
            tool_name="inbound.feishu",
            ok=False,
            error=build_error_payload(
                AgentToolError(code="INPUT_ERROR", message="missing operator id in card action callback")
            ),
        )
    action = _dict(event.get("action"))
    value = _dict(action.get("value"))
    if value.get("om_callback_kind") != "assignment_reserve":
        return build_response(
            tool_name="inbound.feishu",
            ok=True,
            data={
                "kind": "ignored_event",
                "event_type": "card.action.trigger",
                "reason": "unsupported_card_callback_kind",
            },
        )
    options = dict(bot_reply_options or {})
    operation_id = _first_text(
        value.get("operation_id"),
        header.get("event_id"),
        event.get("token"),
    ) or f"feishu_card_{int(time.time() * 1000)}"
    try:
        result = handle_assignment_card_callback(
            callback_value=value,
            sender_id=sender_id,
            allowed_senders=allowed_senders,
            operation_id=operation_id,
            channel="feishu",
            operation_policy=options.get("operation_policy"),
            config=options.get("runtime_config"),
            config_key=options.get("config_key") or config_key,
            config_path=options.get("config_path") or config_path,
            data_config=options.get("data_config"),
            expected_binding=options.get("expected_binding"),
            ledger_trade_events=options.get("ledger_trade_events"),
            ledger_trusted=bool(options.get("ledger_trusted", True)),
            allowed_route_keys=options.get("allowed_route_keys"),
            patch_fn=options.get("patch_fn"),
            runtime_root=options.get("runtime_root"),
            path=options.get("assignment_reserve_db_path"),
            now_ms=options.get("now_ms"),
        )
    except PermissionError as exc:
        return build_response(
            tool_name="inbound.feishu",
            ok=False,
            error=build_error_payload(
                AgentToolError(code="PERMISSION_DENIED", message=str(exc))
            ),
        )
    except ValueError as exc:
        return build_response(
            tool_name="inbound.feishu",
            ok=False,
            error=build_error_payload(
                AgentToolError(code="CONFLICT", message=str(exc))
            ),
        )
    return build_response(
        tool_name="inbound.feishu",
        ok=True,
        data={
            "kind": "card_action",
            "event_type": "card.action.trigger",
            "callback_kind": "assignment_reserve",
            "sender_id": sender_id,
            "result": result,
        },
    )
