"""Thin lazy transport forwarders for built-in Feishu REST and WebSocket adapters.

Importing this module never loads ``src.adapters.feishu`` or ``lark_oapi``.
"""
from __future__ import annotations

from functools import partial
from typing import Any, Callable

from src.application.channels.plugins import channel_plugin_installed, load_channel_plugin
from src.infrastructure.feishu_bitable import http_json, with_tenant_token_retry

HttpJsonFn = Callable[..., dict[str, Any]]
FeishuWsEventCallback = Callable[[dict[str, Any]], None]


def reply_message(
    *,
    app_id: str,
    app_secret: str,
    before_send: Callable[[], None] | None = None,
    message_id: str,
    msg_type: str = "text",
    content: dict[str, Any] | None = None,
    text: str | None = None,
    uuid: str | None = None,
    reply_in_thread: bool | None = None,
    http_json_fn: HttpJsonFn = http_json,
) -> dict[str, Any]:
    post_attempted = False

    def _tracked_http_json(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal post_attempted
        post_attempted = True
        return http_json_fn(*args, **kwargs)

    def _guarded_before_send() -> None:
        if before_send is None:
            return
        try:
            before_send()
        except Exception as exc:
            if post_attempted and hasattr(exc, "provider_attempted"):
                try:
                    exc.provider_attempted = True
                except Exception:
                    pass
            raise

    return load_channel_plugin("feishu", module="bot").reply_message(
        app_id=app_id,
        app_secret=app_secret,
        before_send=_guarded_before_send if before_send is not None else None,
        message_id=message_id,
        msg_type=msg_type,
        content=content,
        text=text,
        uuid=uuid,
        reply_in_thread=reply_in_thread,
        http_json_fn=_tracked_http_json if before_send is not None else http_json_fn,
        token_retry_fn=with_tenant_token_retry,
    )


def reply_text_message(
    *,
    app_id: str,
    app_secret: str,
    message_id: str,
    text: str,
    uuid: str | None = None,
    reply_in_thread: bool | None = None,
    http_json_fn: HttpJsonFn = http_json,
) -> dict[str, Any]:
    return reply_message(
        app_id=app_id,
        app_secret=app_secret,
        message_id=message_id,
        msg_type="text",
        text=text,
        uuid=uuid,
        reply_in_thread=reply_in_thread,
        http_json_fn=http_json_fn,
    )


def add_message_reaction(
    *,
    app_id: str,
    app_secret: str,
    message_id: str,
    emoji_type: str,
    before_send: Callable[[], None] | None = None,
    http_json_fn: HttpJsonFn = http_json,
) -> dict[str, Any]:
    return load_channel_plugin("feishu", module="bot").add_message_reaction(
        app_id=app_id,
        app_secret=app_secret,
        message_id=message_id,
        emoji_type=emoji_type,
        before_send=before_send,
        http_json_fn=http_json_fn,
        token_retry_fn=with_tenant_token_retry,
    )


def send_message(
    *,
    app_id: str,
    app_secret: str,
    open_id: str,
    msg_type: str,
    content: dict[str, Any],
    uuid: str | None = None,
    log_fn: Callable[[dict[str, Any]], Any] | None = None,
    http_json_fn: HttpJsonFn = http_json,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    token_retry_fn = with_tenant_token_retry
    if deadline is not None or cancelled is not None:
        http_json_fn = partial(http_json_fn, deadline=deadline, cancelled=cancelled)
        token_retry_fn = partial(token_retry_fn, deadline=deadline, cancelled=cancelled)
    return load_channel_plugin("feishu", module="bot").send_message(
        app_id=app_id,
        app_secret=app_secret,
        open_id=open_id,
        msg_type=msg_type,
        content=content,
        uuid=uuid,
        log_fn=log_fn,
        http_json_fn=http_json_fn,
        token_retry_fn=token_retry_fn,
    )


def send_text_message(
    *,
    app_id: str,
    app_secret: str,
    open_id: str,
    text: str,
    uuid: str | None = None,
    log_fn: Callable[[dict[str, Any]], Any] | None = None,
    http_json_fn: HttpJsonFn = http_json,
) -> dict[str, Any]:
    return load_channel_plugin("feishu", module="bot").send_text_message(
        app_id=app_id,
        app_secret=app_secret,
        open_id=open_id,
        text=text,
        uuid=uuid,
        log_fn=log_fn,
        http_json_fn=http_json_fn,
        token_retry_fn=with_tenant_token_retry,
    )


def patch_message(
    *,
    app_id: str,
    app_secret: str,
    message_id: str,
    content: dict[str, Any],
    log_fn: Callable[[dict[str, Any]], Any] | None = None,
    http_json_fn: HttpJsonFn = http_json,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    token_retry_fn = with_tenant_token_retry
    if deadline is not None or cancelled is not None:
        http_json_fn = partial(http_json_fn, deadline=deadline, cancelled=cancelled)
        token_retry_fn = partial(token_retry_fn, deadline=deadline, cancelled=cancelled)
    return load_channel_plugin("feishu", module="bot").patch_message(
        app_id=app_id,
        app_secret=app_secret,
        message_id=message_id,
        content=content,
        log_fn=log_fn,
        http_json_fn=http_json_fn,
        token_retry_fn=token_retry_fn,
    )


def send_post_message(
    *,
    app_id: str,
    app_secret: str,
    open_id: str,
    markdown: str,
    uuid: str | None = None,
    log_fn: Callable[[dict[str, Any]], Any] | None = None,
    http_json_fn: HttpJsonFn = http_json,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    token_retry_fn = with_tenant_token_retry
    if deadline is not None or cancelled is not None:
        http_json_fn = partial(http_json_fn, deadline=deadline, cancelled=cancelled)
        token_retry_fn = partial(token_retry_fn, deadline=deadline, cancelled=cancelled)
    return load_channel_plugin("feishu", module="bot").send_post_message(
        app_id=app_id,
        app_secret=app_secret,
        open_id=open_id,
        markdown=markdown,
        uuid=uuid,
        log_fn=log_fn,
        http_json_fn=http_json_fn,
        token_retry_fn=token_retry_fn,
    )


def is_feishu_ws_sdk_available() -> bool:
    if not channel_plugin_installed("feishu"):
        return False
    try:
        return bool(load_channel_plugin("feishu", module="ws_client").is_feishu_ws_sdk_available())
    except Exception:
        return False


def start_feishu_ws_client(
    *,
    app_id: str,
    app_secret: str,
    on_event: FeishuWsEventCallback,
    log_level: str = "info",
) -> None:
    ws_mod = load_channel_plugin("feishu", module="ws_client")
    return ws_mod.start_feishu_ws_client(
        app_id=app_id,
        app_secret=app_secret,
        on_event=on_event,
        log_level=log_level,
    )


__all__ = [
    "FeishuWsEventCallback",
    "HttpJsonFn",
    "add_message_reaction",
    "is_feishu_ws_sdk_available",
    "patch_message",
    "reply_message",
    "reply_text_message",
    "send_message",
    "send_post_message",
    "send_text_message",
    "start_feishu_ws_client",
]
