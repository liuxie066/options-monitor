from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Callable

from domain.domain.multi_tick import (
    SUPPORTED_NOTIFICATION_PROVIDERS,
    normalize_notification_provider,
)
from src.application.channels.feishu import build_feishu_channel_adapter
from src.application.channels.feishu_notification import (
    normalize_feishu_app_send_output,
    resolve_feishu_bot_send_target,
    send_feishu_app_message,
    send_feishu_app_message_process,
)
from src.application.channels.service import ChannelRegistry
from src.application.channels.wechat_clawbot.adapter import build_wechat_clawbot_channel_adapter
from src.application.channels.wechat_clawbot.notification import (
    normalize_wechat_clawbot_send_output,
    send_wechat_clawbot_message_process,
)


@dataclass(frozen=True)
class NotificationDeliveryAdapter:
    send_fn: Callable[..., Any]
    normalize_fn: Callable[..., dict[str, Any]]
    failure_stage: str


def build_notification_idempotency_key(
    *,
    run_id: str,
    account: str,
    renderer: str,
) -> str:
    raw = "\n".join(
        [
            str(run_id or "").strip(),
            str(account or "").strip().lower(),
            str(renderer or "").strip(),
        ]
    )
    return "om-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def build_notification_transport_key(logical_key: str) -> str:
    """Map a stable logical delivery key to a provider-safe compact key."""

    value = str(logical_key or "").strip()
    if not value:
        raise ValueError("logical notification idempotency key is required")
    return "om-" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def notification_target_reference(target: Any) -> str | None:
    """Return a stable audit-safe reference without retaining the recipient identifier."""

    value = str(target or "").strip()
    if not value:
        return None
    return "target:sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def normalize_notification_delivery_result(
    send_result: Any,
    *,
    normalize_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    if isinstance(send_result, dict) and ("delivery_confirmed" in send_result or "command_ok" in send_result):
        return dict(send_result)
    try:
        return normalize_fn(send_result=getattr(send_result, "raw", send_result))
    except TypeError:
        return normalize_fn(
            returncode=int(getattr(send_result, "returncode", 0) or 0),
            stdout=str(getattr(send_result, "stdout", "") or ""),
            stderr=str(getattr(send_result, "stderr", "") or ""),
        )


def delivery_exception_result(exc: Exception) -> dict[str, Any]:
    """Build the normalized delivery result dict for a send timeout or exception."""
    import subprocess

    if isinstance(exc, subprocess.TimeoutExpired):
        return {
            "ok": False,
            "command_ok": False,
            "delivery_confirmed": False,
            "returncode": 124,
            "message": f"TimeoutExpired: {exc}",
            "error_code": "SEND_TIMEOUT",
        }
    return {
        "ok": False,
        "command_ok": False,
        "delivery_confirmed": False,
        "returncode": 1,
        "message": f"{type(exc).__name__}: {exc}",
        "error_code": "SEND_EXCEPTION",
    }


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def delivery_outcome_fields(
    normalized: dict[str, Any],
    *,
    reason: Any,
    provider: Any,
    channel: Any,
    message_len: int,
) -> dict[str, Any]:
    """Project common delivery receipt fields from a normalized adapter result."""
    raw_message_id = _optional_str(normalized.get("message_id"))
    raw_send_message = _optional_str(normalized.get("message"))
    command_ok = bool(normalized.get("command_ok") or normalized.get("ok"))
    delivery_confirmed = bool(
        normalized.get("delivery_confirmed") or (normalized.get("ok") and raw_message_id)
    )
    status = "sent" if delivery_confirmed else ("unconfirmed" if command_ok else "failed")
    return {
        "enabled": True,
        "status": status,
        "reason": reason,
        "provider": provider,
        "channel": channel,
        "target_set": True,
        "delivery_confirmed": delivery_confirmed,
        "message_id": raw_message_id,
        "command_ok": command_ok,
        "returncode": int(normalized.get("returncode") or (0 if command_ok else 1)),
        "error_code": normalized.get("error_code"),
        "message_len": message_len,
        "send_message": raw_send_message,
    }


def build_notification_channel_registry() -> ChannelRegistry:
    return ChannelRegistry(
        (
            build_feishu_channel_adapter(),
            build_wechat_clawbot_channel_adapter(),
        )
    )


def select_notification_delivery_adapter(provider: Any) -> NotificationDeliveryAdapter:
    resolved_provider = normalize_notification_provider(provider)
    try:
        channel_adapter = build_notification_channel_registry().require(resolved_provider)
    except ValueError as exc:
        allowed = ", ".join(SUPPORTED_NOTIFICATION_PROVIDERS)
        raise ValueError(f"unsupported notification provider: {provider}; expected one of: {allowed}") from exc
    if channel_adapter.send_fn is None or channel_adapter.normalize_fn is None:
        raise ValueError(f"notification channel is missing outbound send support: {resolved_provider}")
    return NotificationDeliveryAdapter(
        send_fn=channel_adapter.send_fn,
        normalize_fn=channel_adapter.normalize_fn,
        failure_stage=channel_adapter.failure_stage,
    )
