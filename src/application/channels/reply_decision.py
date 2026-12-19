from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable
from src.application.payload_helpers import as_dict as _dict
from src.application.payload_helpers import first_text as _first_text


PERMISSION_DENIED_CODE = "PERMISSION_DENIED"


@dataclass(frozen=True)
class InboundReplyDecision:
    should_send: bool
    status: dict[str, Any]
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    inbound_result: dict[str, Any] = field(default_factory=dict)
    send_reason: str = "sent"


def decide_inbound_reply(
    inbound: dict[str, Any],
    *,
    reply_enabled: bool,
    max_reply_chars: int,
    permission_denied_message_fn: Callable[[dict[str, Any]], str] | None = None,
) -> InboundReplyDecision:
    data = inbound_message_data(inbound)
    if data is None:
        return InboundReplyDecision(False, {"attempted": False, "ok": True, "reason": "not_message"})

    inbound_result = inbound_message_result(data)
    permission_denied = inbound_error_code(inbound_result) == PERMISSION_DENIED_CODE
    if permission_denied and permission_denied_should_stay_silent(inbound_result):
        return InboundReplyDecision(
            False,
            {"attempted": False, "ok": True, "reason": "permission_denied"},
            data=data,
            inbound_result=inbound_result,
        )
    if not reply_enabled:
        return InboundReplyDecision(
            False,
            {"attempted": False, "ok": True, "reason": "reply_disabled"},
            data=data,
            inbound_result=inbound_result,
        )

    observation_code = inbound_error_code(inbound_result)
    if observation_code in {"INBOUND_PROCESSING", "INBOUND_INCOMPLETE"}:
        return InboundReplyDecision(
            False,
            {"attempted": False, "ok": True, "reason": observation_code.lower()},
            data=data,
            inbound_result=inbound_result,
        )

    meta = _dict(inbound_result.get("meta"))
    if meta.get("retired_model_replay") is True:
        return InboundReplyDecision(
            False,
            {"attempted": False, "ok": True, "reason": "retired_model_replay"},
            data=data,
            inbound_result=inbound_result,
        )
    if meta.get("suppress_reply_delivery") is True:
        suppress_reason = str(meta.get("suppress_reply_reason") or "").strip() or "sensitive_idempotent_replay"
        return InboundReplyDecision(
            False,
            {"attempted": False, "ok": True, "reason": suppress_reason},
            data=data,
            inbound_result=inbound_result,
        )
    if meta.get("idempotent_replay") is True:
        result_data = _dict(inbound_result.get("data"))
        decision_info = _dict(result_data.get("decision"))
        bot_meta = _dict(meta.get("bot", meta.get("assistant")))
        render_route = str(inbound_result.get("render_route") or bot_meta.get("route") or "").strip()
        decision_reason = str(decision_info.get("reason") or "").strip()
        if (
            str(meta.get("reply_route") or "").strip() == "analysis"
            or str(meta.get("sensitivity") or "").strip() not in ("", "none")
            or render_route.startswith("analysis")
            or decision_reason.startswith("analysis_")
            or isinstance(result_data.get("analysis_control"), dict)
        ):
            return InboundReplyDecision(
                False,
                {"attempted": False, "ok": True, "reason": "sensitive_idempotent_replay"},
                data=data,
                inbound_result=inbound_result,
            )

    response_text = trim_reply(str(data.get("response_text") or ""), max_chars=max_reply_chars)
    send_reason = "permission_denied_sent" if permission_denied else "sent"
    if not response_text and permission_denied and permission_denied_message_fn is not None:
        response_text = trim_reply(permission_denied_message_fn(inbound_result), max_chars=max_reply_chars)
    if not response_text:
        return InboundReplyDecision(
            False,
            {"attempted": False, "ok": True, "reason": "empty_response"},
            data=data,
            inbound_result=inbound_result,
        )
    return InboundReplyDecision(
        True,
        {},
        text=response_text,
        data=data,
        inbound_result=inbound_result,
        send_reason=send_reason,
    )


def inbound_message_data(inbound: dict[str, Any]) -> dict[str, Any] | None:
    data = _dict(inbound.get("data"))
    return data if data.get("kind") == "message" else None


def inbound_message_result(data: dict[str, Any]) -> dict[str, Any]:
    return _dict(data.get("inbound_result"))


def inbound_error_code(inbound_result: dict[str, Any]) -> str | None:
    error = _dict(inbound_result.get("error"))
    return _first_text(error.get("code"))


def inbound_command_id(inbound_result: dict[str, Any]) -> str | None:
    data = _dict(inbound_result.get("data"))
    return _first_text(inbound_result.get("command_id"), data.get("command_id"))


def permission_denied_should_stay_silent(inbound_result: dict[str, Any]) -> bool:
    error = _dict(inbound_result.get("error"))
    details = _dict(error.get("details"))
    reason = str(details.get("reason") or "").strip()
    message = str(error.get("message") or "").strip()
    return reason in {"sender_not_allowed", "missing_sender"} or message in {
        "sender is not allowed to use Bot control",
        "sender is not allowed to use inbound control",
    }


def permission_denied_message(inbound_result: dict[str, Any]) -> str:
    error = _dict(inbound_result.get("error"))
    message = str(error.get("message") or "写入权限未开启").strip()
    hint = str(error.get("hint") or "").strip()
    return f"{message}{(' ' + hint) if hint else ''}".strip()


def trim_reply(value: str, *, max_chars: int) -> str:
    text = str(value or "").strip()
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 20)].rstrip() + "\n...(truncated)"


def public_inbound_summary(inbound: dict[str, Any]) -> dict[str, Any]:
    data = _dict(inbound.get("data"))
    error = _dict(inbound.get("error"))
    result = _dict(data.get("inbound_result")) or _dict(data.get("result"))
    result_data = _dict(result.get("data"))
    control = _dict(result_data.get("control"))
    decision = _dict(result_data.get("decision"))
    bot_config = _dict(_dict(result.get("meta")).get("bot", _dict(result.get("meta")).get("assistant")))
    return {
        key: value
        for key, value in {
            "ok": bool(inbound.get("ok", False)),
            "kind": data.get("kind"),
            "status": data.get("status") or result.get("status"),
            "intent_name": result.get("intent_name") or control.get("intent_name"),
            "tool_name": result.get("tool_name") or control.get("tool_name"),
            "route": result.get("render_route") or bot_config.get("route"),
            "decision_reason": decision.get("reason"),
            "error_code": error.get("code"),
        }.items()
        if value is not None
    }


__all__ = [
    "InboundReplyDecision",
    "PERMISSION_DENIED_CODE",
    "decide_inbound_reply",
    "public_inbound_summary",
    "inbound_command_id",
    "inbound_error_code",
    "inbound_message_data",
    "inbound_message_result",
    "permission_denied_message",
    "permission_denied_should_stay_silent",
    "trim_reply",
]
