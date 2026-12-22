from __future__ import annotations

from typing import Any

from src.application.agent_tool_contracts import AgentToolError
from src.application.bot.config_scope import (
    BotConfigScopeError,
    config_scope_error_message,
    resolve_trusted_config_scope,
)
from src.application.bot.contracts import AppResult, new_id
from src.application.analysis_routing import (
    PROMPT_NOT_OPEN_TEXT,
    analysis_control_replacement,
    sha256_utf8,
)
from src.application.bot.control.config_loader import load_bot_read_scope
from src.application.bot.host_store import BotHostStore
from src.application.conversation_scope import derive_session_id


def build_analysis_session_identity(request: Any) -> tuple[str, dict[str, str]]:
    """Build the canonical (session_key, trusted_identity) shared by live /prompt runs and cancellation."""
    try:
        primary_market, resolved_path, authority_scope = resolve_trusted_config_scope(
            config_key=request.config_key,
            config_path=request.config_path,
        )
    except BotConfigScopeError as exc:
        raise AgentToolError(code="CHANNEL_NOT_READY", message=config_scope_error_message(exc.reason)) from exc
    try:
        _markets, generation = _channel_read_scope(request.bot_config_path, primary_market)
    except (OSError, RuntimeError, ValueError, AgentToolError):
        generation = ""  # Exact trusted identity below can still cancel one older active run.
    conversation = (
        None
        if request.conversation_id == f"{request.channel}:{request.sender_id}"
        else request.conversation_id
    )
    session_key = _channel_session_key(
        channel=request.channel,
        sender_id=request.sender_id,
        conversation_id=conversation,
        authority_scope=_session_authority(authority_scope, generation),
    )
    identity = {
        "authenticated_channel": str(request.channel),
        "authenticated_sender_id": str(request.sender_id),
        "authenticated_conversation_id": str(conversation or ""),
        "authority_scope": authority_scope,
        "config_path": resolved_path,
    }
    return session_key, identity


def cancel_channel_analysis(
    *,
    request: Any,
    audit_store: Any,
    claim_command_id: str | None = None,
    claim_token: str | None = None,
) -> dict[str, Any]:
    # Sender authorization is performed by the inbound owner before this facade.
    native_msg_id = getattr(request, "native_message_id", None) or getattr(request, "message_id", None)
    native_text = getattr(request, "native_text", None)
    if (
        not native_msg_id
        or not getattr(request, "sender_id", None)
        or getattr(request, "channel", None) != "feishu"
        or not isinstance(native_text, str)
        or not native_text
    ):
        raise AgentToolError(code="INPUT_ERROR", message="analysis control identity unavailable")
    if getattr(request, "chat_kind", "unknown") != "private" or getattr(request, "origin", "unknown") != "direct_text":
        raise AgentToolError(code="INPUT_ERROR", message="analysis control requires trusted private direct text")
    session_key, identity = build_analysis_session_identity(request)
    store = BotHostStore(audit_store.path)
    return audit_store.record_analysis_control_once(
        channel=request.channel,
        sender_id=request.sender_id,
        conversation_id=request.conversation_id or f"{request.channel}:{request.sender_id}",
        message_id=str(native_msg_id),
        text=native_text,
        raw_text_sha256=sha256_utf8(native_text),
        claim_command_id=claim_command_id,
        claim_token=claim_token,
        claim_authorization=request.replay_authorization if claim_token is not None else None,
        scope=session_key,
        resolve=lambda connection: store.cancel_session_run(
            session_key,
            connection=connection,
            trusted_identity=identity,
        ),
    )


def run_channel_request(
    *,
    user_message: str,
    config_key: str | None,
    config_path: str | None = None,
    request_id: str | None = None,
    reference_year: int | None = None,
    bot_config_path: str | None = None,
    channel: str | None = None,
    sender_id: str | None = None,
    conversation_id: str | None = None,
    host_db_path: str | None = None,
    control_preview_specs: tuple[dict[str, object], ...] = (),
    control_context: tuple[dict[str, Any], ...] = (),
    received_monotonic: float | None = None,
    authenticated_sender_id: str | None = None,
    reply_builder: Any = None,
) -> AppResult:
    """Legacy channel model harness entry retired in Stage 0b."""
    del (
        user_message,
        config_key,
        config_path,
        reference_year,
        bot_config_path,
        channel,
        sender_id,
        conversation_id,
        host_db_path,
        control_preview_specs,
        control_context,
        received_monotonic,
        authenticated_sender_id,
        reply_builder,
    )
    effective_request_id = request_id or new_id("req")
    return AppResult(
        status="not_ready",
        user_response=PROMPT_NOT_OPEN_TEXT,
        error={"code": "LEGACY_MODEL_PATH_DISABLED", "reason": "legacy_channel_facade_disabled"},
        request_id=effective_request_id,
        decision_trace={"legacy_model_disabled": True},
        ok=False,
    )


def _channel_session_key(
    *,
    channel: str | None,
    sender_id: str | None,
    conversation_id: str | None,
    authority_scope: str,
) -> str:
    channel_key = str(channel or "").strip().lower()
    sender_key = str(sender_id or "").strip()
    if not channel_key or not sender_key:
        raise ValueError("authenticated channel identity is required")
    conversation_key = str(conversation_id or "").strip() or f"sender:{sender_key}"
    return derive_session_id(
        channel_key,
        sender_key,
        conversation_key,
        authority_scope,
    )


def _channel_read_scope(config_path: str | None, primary_market: str) -> tuple[frozenset[str], str]:
    if not str(config_path or "").strip():
        return frozenset({primary_market}), ""
    return load_bot_read_scope(config_path=config_path, primary_market=primary_market)


def _session_authority(authority_scope: str, generation: str) -> str:
    return f"{authority_scope}|{generation}" if generation else authority_scope


__all__ = [
    "BotConfigScopeError",
    "analysis_control_replacement",
    "build_analysis_session_identity",
    "cancel_channel_analysis",
    "config_scope_error_message",
    "resolve_trusted_config_scope",
    "run_channel_request",
]
