"""Feishu SDK connectivity and event payload adaptation; loaded lazily on demand."""
from __future__ import annotations

import logging
from typing import Any, Callable

FeishuWsEventCallback = Callable[[dict[str, Any]], None]
LOG = logging.getLogger(__name__)


def is_feishu_ws_sdk_available() -> bool:
    """Check whether the optional lark-oapi SDK can be imported."""
    try:
        import lark_oapi  # noqa: F401
    except Exception:
        return False
    return True


def feishu_event_model_to_payload(event: Any) -> dict[str, Any]:
    header = _getattr(event, "header")
    event_body = _getattr(event, "event")
    event_type = _text(_getattr(header, "event_type")) or "im.message.receive_v1"
    if event_type == "card.action.trigger":
        operator = _getattr(event_body, "operator")
        action = _getattr(event_body, "action")
        context = _getattr(event_body, "context")
        return {
            "schema": _text(_getattr(event, "schema")) or "2.0",
            "header": {
                "event_id": _text(_getattr(header, "event_id")),
                "event_type": "card.action.trigger",
                "create_time": _text(_getattr(header, "create_time")),
                "tenant_key": _text(_getattr(header, "tenant_key")),
                "app_id": _text(_getattr(header, "app_id")),
            },
            "event": {
                "operator": {
                    "open_id": _text(_getattr(operator, "open_id")),
                    "user_id": _text(_getattr(operator, "user_id")),
                    "union_id": _text(_getattr(operator, "union_id")),
                },
                "token": _text(_getattr(event_body, "token")),
                "action": {
                    "tag": _text(_getattr(action, "tag")),
                    "value": _getattr(action, "value") if isinstance(_getattr(action, "value"), dict) else {},
                },
                "context": {
                    "open_message_id": _text(_getattr(context, "open_message_id")),
                    "open_chat_id": _text(_getattr(context, "open_chat_id")),
                },
            },
        }
    sender = _getattr(event_body, "sender")
    sender_id = _getattr(sender, "sender_id")
    message = _getattr(event_body, "message")

    return {
        "schema": _text(_getattr(event, "schema")) or "2.0",
        "header": {
            "event_id": _text(_getattr(header, "event_id")),
            "event_type": event_type,
            "create_time": _text(_getattr(header, "create_time")),
            "tenant_key": _text(_getattr(header, "tenant_key")),
            "app_id": _text(_getattr(header, "app_id")),
        },
        "event": {
            "sender": {
                "sender_id": {
                    "open_id": _text(_getattr(sender_id, "open_id")),
                    "user_id": _text(_getattr(sender_id, "user_id")),
                    "union_id": _text(_getattr(sender_id, "union_id")),
                },
                "sender_type": _text(_getattr(sender, "sender_type")),
                "tenant_key": _text(_getattr(sender, "tenant_key")),
            },
            "message": {
                "message_id": _text(_getattr(message, "message_id")),
                "root_id": _text(_getattr(message, "root_id")),
                "parent_id": _text(_getattr(message, "parent_id")),
                "chat_id": _text(_getattr(message, "chat_id")),
                "thread_id": _text(_getattr(message, "thread_id")),
                "chat_type": _text(_getattr(message, "chat_type")),
                "message_type": _text(_getattr(message, "message_type")),
                "content": _text(_getattr(message, "content")),
                "mentions": [
                    {"key": _text(_getattr(mention, "key")),
                     "id": {field: _text(_getattr(_getattr(mention, "id"), field))
                            for field in ("open_id", "user_id", "union_id")},
                     "tenant_key": _text(_getattr(mention, "tenant_key"))}
                    for mention in (_getattr(message, "mentions") or [])
                ],
            },
        },
    }


def start_feishu_ws_client(
    *,
    app_id: str,
    app_secret: str,
    on_event: FeishuWsEventCallback,
    event_to_payload_fn: Callable[[Any], dict[str, Any]] = feishu_event_model_to_payload,
    log_level: str = "info",
) -> None:
    try:
        import lark_oapi as lark
        from lark_oapi.core.enum import LogLevel
    except Exception as exc:
        raise RuntimeError(
            "lark-oapi is required for Feishu long-connection inbound; "
            "install with requirements/feishu.txt -c constraints/server.txt"
        ) from exc

    def _on_message(event: Any) -> None:
        try:
            on_event(event_to_payload_fn(event))
        except Exception:
            LOG.exception("failed to enqueue Feishu WebSocket event")

    builder = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(_on_message)
    )
    register_card = getattr(builder, "register_p2_card_action_trigger", None)
    if callable(register_card):
        builder = register_card(_on_message)
    handler = builder.build()
    client = lark.ws.Client(
        app_id=app_id,
        app_secret=app_secret,
        event_handler=handler,
        log_level=getattr(LogLevel, str(log_level or "").strip().upper(), LogLevel.INFO),
    )
    client.start()


def _getattr(value: Any, name: str) -> Any:
    return getattr(value, name, None) if value is not None else None


def _text(value: Any) -> str:
    return str(value or "").strip()
