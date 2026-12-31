from __future__ import annotations

import logging
from typing import Any, Callable

from src.application.channels.plugins import channel_plugin_installed, load_channel_plugin


FeishuWsEventCallback = Callable[[dict[str, Any]], None]
LOG = logging.getLogger("src.application.plugins.feishu.ws_client")


def is_feishu_ws_sdk_available() -> bool:
    if not channel_plugin_installed("feishu"):
        return False
    try:
        load_channel_plugin("feishu")
        import lark_oapi  # noqa: F401
    except Exception:
        return False
    return True


def start_feishu_ws_client(
    *,
    app_id: str,
    app_secret: str,
    on_event: FeishuWsEventCallback,
    log_level: str = "info",
) -> None:
    return load_channel_plugin("feishu", module="ws_client").start_feishu_ws_client(
        app_id=app_id, app_secret=app_secret, on_event=on_event, log_level=log_level,
        event_to_payload_fn=feishu_event_model_to_payload,
    )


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


def _getattr(value: Any, name: str) -> Any:
    return getattr(value, name, None) if value is not None else None


def _text(value: Any) -> str:
    return str(value or "").strip()

