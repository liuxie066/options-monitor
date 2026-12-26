from __future__ import annotations

import json
import hashlib
import logging
import os
import shlex
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, cast

from domain.domain.multi_tick import WECHAT_CLAWBOT_NOTIFICATION_PROVIDER
from src.application.agent_tool_config import load_runtime_config
from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response, mask_path
from src.application.analysis_routing import (
    ANALYSIS_REPLY_ROUTE,
    DETERMINISTIC_REPLY_ROUTE,
    classify_sensitive_routing,
)
from src.application.bot.control.audit import InboundAuditStore, default_audit_db_path
from src.application.bot.control.contracts import BotInboundRequest
from src.application.bot.control.policy import (check_sender_allowed, check_reply_authorization,
                                              ReplyAuthorizationError, reply_authorization_predicate, require_inbound_channel)
from src.application.channels.reply_decision import (
    decide_inbound_reply,
    inbound_command_id as _inbound_command_id,
    inbound_message_data as _inbound_message_data,
    inbound_message_result as _inbound_message_result,
    permission_denied_message,
)
from src.application.channels.service import ChannelService
from src.application.channels.wechat_clawbot.adapter import build_wechat_clawbot_inbound_channel_service
from src.application.channels.wechat_clawbot.binding import (
    refresh_wechat_clawbot_binding_from_inbound_message,
    refresh_wechat_clawbot_binding_from_reply,
    snapshot_wechat_clawbot_binding_generation_for_message,
    snapshot_wechat_clawbot_binding_target,
)
from src.application.channels.wechat_clawbot.ilink_client import DEFAULT_ILINK_BASE_URL, WechatClawbotClient
from src.application.channels.wechat_clawbot.message import (
    extract_first_string,
    extract_messages,
    message_chat_key,
    message_context_token,
    message_group_id,
    message_id,
    message_text,
    message_user_id,
    response_code,
    response_message_id,
    response_success,
    wechat_message_provenance,
)
from src.application.channels.wechat_clawbot._state import _load_store_json, _state_store
from src.application.channels.wechat_clawbot.state import DEFAULT_WECHAT_CLAWBOT_LABEL
from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore
from src.application.conversation_scope import wechat_window_conversation_id
from src.application.bot.host_schema import (
    effective_reply_payload_expiry,
    verify_reply_payload_integrity,
)
from src.application.bot.host_store import (
    BotHostStore,
    ReplyPayloadConflictError,
    purge_existing_expired_replies,
)
from src.application.inbound_audit_paths import resolve_audit_db_path
from src.infrastructure.io_utils import utc_now
from src.infrastructure.private_storage import private_path
from src.application.payload_helpers import as_dict as _dict
from src.application.payload_helpers import first_text as _first_text
from src.application.channels.reply_decision import public_inbound_summary as _public_inbound_summary
from src.application.payload_helpers import config_bool as _config_bool
from src.application.payload_helpers import config_positive_int as _config_positive_int
from src.application.file_locks import single_instance_lock


ExecuteToolFn = Callable[[str, dict[str, Any]], dict[str, Any]]
ClientFactory = Callable[..., WechatClawbotClient]
DEFAULT_WECHAT_REPLY_MAX_CHARS = 3500
DEFAULT_WECHAT_POLL_INTERVAL_SEC = 3.0
DEFAULT_WECHAT_KEEPALIVE_INTERVAL_SEC = 1800.0

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class WechatClawbotServeSettings:
    base: Path
    label: str = DEFAULT_WECHAT_CLAWBOT_LABEL
    state_dir: str | None = None
    config_key: str | None = None
    config_path: str | None = None
    bot_config_path: str | None = None
    audit_db: str | None = None
    allowed_senders: str | None = None
    allowed_senders_fn: Callable[[], str | None] | None = field(default=None, repr=False, compare=False)
    reply_enabled: bool = True
    max_reply_chars: int = DEFAULT_WECHAT_REPLY_MAX_CHARS
    poll_interval_sec: float = DEFAULT_WECHAT_POLL_INTERVAL_SEC
    keepalive_interval_sec: float = DEFAULT_WECHAT_KEEPALIVE_INTERVAL_SEC
    timeout_sec: int = 20

    def validate_for_serve(self) -> None:
        if not (self.config_path or self.config_key):
            raise AgentToolError(
                code="CONFIG_ERROR",
                message="missing inbound runtime config scope for WeChat ClawBot",
                hint="Pass --config-key us/hk or --config-path.",
            )
        if not self.allowed_senders:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message="missing inbound sender allowlist for WeChat ClawBot",
                hint="Pass --allowed-senders wechat:<from_user_id>.",
            )
        state = _load_store_json(_state_store(base=self.base, label=self.label, state_dir=self.state_dir).load_state, default={})
        if not str(state.get("bot_token") or "").strip():
            raise AgentToolError(
                code="STATE_ERROR",
                message="WeChat ClawBot bot_token is missing; run connect first",
                hint=f"Run {self.connect_command_template()} and scan the QR code.",
            )
        if self.poll_interval_sec < 0:
            raise AgentToolError(code="CONFIG_ERROR", message="wechat_clawbot poll_interval_sec must be >= 0")
        if self.keepalive_interval_sec < 0:
            raise AgentToolError(code="CONFIG_ERROR", message="wechat_clawbot keepalive_interval_sec must be >= 0")

    def connect_command_template(self, *, name: str = "ops") -> str:
        command = ["./om", "channel", "wechat-clawbot", "connect", "--label", self.label, "--name", str(name or "ops")]
        if self.state_dir:
            command.extend(["--state-dir", self.state_dir])
        return " ".join(shlex.quote(str(part)) for part in command)

    def redacted_status(self) -> dict[str, Any]:
        store = _state_store(base=self.base, label=self.label, state_dir=self.state_dir)
        state: dict[str, Any] = {}
        try:
            state = _load_store_json(store.load_state, default={})
        except AgentToolError:
            state = {}
        return {
            "label": self.label,
            "state_dir": mask_path(store.state_dir),
            "config_key": self.config_key,
            "config_path": mask_path(self.config_path),
            "bot_config_path": mask_path(self.bot_config_path),
            "audit_db": mask_path(self.audit_db),
            "allowed_senders_configured": bool(self.allowed_senders),
            "bot_token_configured": bool(str(state.get("bot_token") or "").strip()),
            "base_url_configured": bool(str(state.get("base_url") or "").strip()),
            "connect_command_template": "./om channel wechat-clawbot connect --label <label> --name <name>",
            "reply_enabled": bool(self.reply_enabled),
            "max_reply_chars": int(self.max_reply_chars),
            "poll_interval_sec": float(self.poll_interval_sec),
            "keepalive_interval_sec": float(self.keepalive_interval_sec),
            "timeout_sec": int(self.timeout_sec),
        }


def build_wechat_clawbot_serve_settings(
    *,
    base: Path,
    label: str | None = None,
    state_dir: str | None = None,
    config_key: str | None = None,
    config_path: str | None = None,
    bot_config_path: str | None = None,
    audit_db: str | None = None,
    allowed_senders: str | None = None,
    reply_enabled: bool | None = None,
    max_reply_chars: int | None = None,
    poll_interval_sec: float | None = None,
    keepalive_interval_sec: float | None = None,
    timeout_sec: int | None = None,
) -> WechatClawbotServeSettings:
    from src.application.bot.control.settings import BotSettings

    bot_cfg = _load_bot_behavior_config(config_path=bot_config_path)
    behavior_cfg = _dict(_dict(bot_cfg.get("inbound")).get("wechat_clawbot"))
    bot_settings = BotSettings.from_runtime_config(bot_cfg)
    default_config_key = (
        bot_settings.default_market_scope
        if bot_settings.default_market_scope in {"us", "hk"}
        else None
    )
    resolved_config_path = _first_text(config_path)
    return WechatClawbotServeSettings(
        base=base,
        label=_first_text(label, behavior_cfg.get("label")) or DEFAULT_WECHAT_CLAWBOT_LABEL,
        state_dir=_first_text(state_dir, behavior_cfg.get("state_dir")),
        config_key=_normalize_config_key(_first_text(config_key, None if resolved_config_path else default_config_key)),
        config_path=resolved_config_path,
        bot_config_path=_first_text(bot_config_path),
        audit_db=_first_text(audit_db),
        allowed_senders=_first_text(allowed_senders, behavior_cfg.get("allowed_senders")),
        allowed_senders_fn=(lambda: allowed_senders) if allowed_senders is not None else
            lambda: _first_text(_dict(_dict(_load_bot_behavior_config(config_path=bot_config_path).get("inbound")).get("wechat_clawbot")).get("allowed_senders")),
        reply_enabled=_config_bool(reply_enabled, behavior_cfg.get("reply_enabled"), default=True),
        max_reply_chars=_config_positive_int(
            max_reply_chars,
            behavior_cfg.get("max_reply_chars"),
            default=DEFAULT_WECHAT_REPLY_MAX_CHARS,
        ),
        poll_interval_sec=_config_non_negative_float(
            poll_interval_sec,
            behavior_cfg.get("poll_interval_sec"),
            default=DEFAULT_WECHAT_POLL_INTERVAL_SEC,
        ),
        keepalive_interval_sec=_config_non_negative_float(
            keepalive_interval_sec,
            behavior_cfg.get("keepalive_interval_sec"),
            default=DEFAULT_WECHAT_KEEPALIVE_INTERVAL_SEC,
        ),
        timeout_sec=_config_positive_int(timeout_sec, behavior_cfg.get("timeout_sec"), default=20),
    )


def check_wechat_clawbot_serve_settings(settings: WechatClawbotServeSettings) -> dict[str, Any]:
    ok = True
    error: dict[str, Any] | None = None
    try:
        require_inbound_channel("wechat_clawbot", settings.bot_config_path)
        settings.validate_for_serve()
    except AgentToolError as err:
        ok = False
        error = build_error_payload(err)
    return build_response(
        tool_name="wechat_clawbot.serve.check",
        ok=ok,
        data={"settings": settings.redacted_status()},
        error=error,
    )


def handle_wechat_clawbot_message(
    payload: dict[str, Any],
    *,
    base: Path | None = None,
    label: str = DEFAULT_WECHAT_CLAWBOT_LABEL,
    state_dir: str | None = None,
    config_key: str | None = None,
    config_path: str | None = None,
    audit_db: str | None = None,
    execute_tool_fn: ExecuteToolFn | None = None,
    allowed_senders: str | None = None,
    bot_settings: Any | None = None,
    bot_config_path: str | None = None,
    bot_reply_options: dict[str, Any] | None = None,
    received_monotonic: float | None = None,
    binding_snapshot: tuple[bool, tuple[str, dict[str, Any]] | None] | None = None,
) -> dict[str, Any]:
    try:
        require_inbound_channel("wechat_clawbot", bot_config_path)
    except AgentToolError as exc:
        return build_response(tool_name="inbound.wechat_clawbot", ok=False, error=build_error_payload(exc))
    received_monotonic = time.monotonic() if received_monotonic is None else received_monotonic
    text = message_text(payload)
    if not text:
        return build_response(
            tool_name="inbound.wechat_clawbot",
            ok=True,
            data={"kind": "ignored_message", "reason": "empty_or_non_text"},
        )

    try:
        adapter_kwargs: dict[str, Any] = {
            "base": base,
            "label": label,
            "state_dir": state_dir,
            "config_key": config_key,
            "config_path": config_path,
            "audit_db": audit_db,
            "bot_config_path": bot_config_path,
            "received_monotonic": received_monotonic,
            "bot_reply_options": bot_reply_options,
        }
        if binding_snapshot is not None:
            adapter_kwargs["binding_snapshot"] = binding_snapshot
        request = wechat_clawbot_message_to_bot_request(
            payload,
            **adapter_kwargs,
        )
    except AgentToolError as exc:
        return build_response(
            tool_name="inbound.wechat_clawbot",
            ok=False,
            error=build_error_payload(exc),
        )

    kwargs: dict[str, Any] = {"allowed_senders": allowed_senders}
    if execute_tool_fn is not None:
        kwargs["execute_tool_fn"] = execute_tool_fn
    settings = bot_settings or _bot_settings(bot_config_path=bot_config_path)

    from src.application.bot.control.runtime import handle_bot_turn

    kwargs["settings"] = settings
    turn = handle_bot_turn(request, **kwargs)
    inbound_result = turn.public_payload()
    return build_response(
        tool_name="inbound.wechat_clawbot",
        ok=turn.ok,
        data={
            "kind": "message",
            "request": request.public_payload(),
            "response_text": turn.response_text,
            "inbound_result": inbound_result,
        },
        error=turn.error if not turn.ok else None,
        meta=dict(turn.meta or {}),
    )


def wechat_clawbot_message_to_bot_request(
    payload: dict[str, Any],
    *,
    base: Path | None = None,
    label: str = DEFAULT_WECHAT_CLAWBOT_LABEL,
    state_dir: str | None = None,
    config_key: str | None = None,
    config_path: str | None = None,
    audit_db: str | None = None,
    bot_config_path: str | None = None,
    bot_reply_options: dict[str, Any] | None = None,
    received_monotonic: float | None = None,
    binding_snapshot: tuple[bool, tuple[str, dict[str, Any]] | None] | None = None,
) -> BotInboundRequest:
    received_monotonic = time.monotonic() if received_monotonic is None else received_monotonic
    sender_id = message_user_id(payload)
    if not sender_id:
        raise AgentToolError(code="INPUT_ERROR", message="failed to extract WeChat ClawBot sender id")
    chat_key = message_chat_key(payload)
    context_token = message_context_token(payload)
    group_id = message_group_id(payload) or None
    base_path = (base or Path.cwd()).expanduser()
    resolved_label = str(label or DEFAULT_WECHAT_CLAWBOT_LABEL)
    store = _state_store(base=base_path, label=resolved_label, state_dir=state_dir)
    has_binding_snapshot = binding_snapshot is not None and binding_snapshot[0]
    if has_binding_snapshot:
        matched_pair = binding_snapshot[1]
    else:
        matched_pair = _matching_binding_for_request(
            store,
            sender_id=sender_id,
            group_id=group_id,
            chat_key=chat_key,
        )
    matched_binding = (
        matched_pair[1]
        if (
            matched_pair is not None
            and not group_id
            and not str(matched_pair[1].get("group_id") or "").strip()
        )
        else None
    )
    matched_binding_generation = (
        store.binding_generation_for_match(matched_pair[0], matched_pair[1])
        if matched_pair is not None
        else None
    )
    provenance = wechat_message_provenance(
        payload,
        matched_binding=matched_binding,
        require_binding=True,
    )
    text = provenance.normalized_text
    if not text:
        raise AgentToolError(code="INPUT_ERROR", message="failed to extract WeChat ClawBot text message")
    payload_sensitivity = classify_sensitive_routing(
        text=text,
        native_text=provenance.native_text,
        raw_payload=payload,
    )
    reply_context = {
        **(bot_reply_options or {}),
        "provider": WECHAT_CLAWBOT_NOTIFICATION_PROVIDER,
        "reply_sender_identity": str(store.state_dir.resolve()),
        "base": str(base_path),
        "label": resolved_label,
        "state_dir": str(store.state_dir),
        "to_user_id": sender_id,
        "context_token": context_token,
        "group_id": group_id,
        "chat_key": chat_key,
        "binding_generation": matched_binding_generation,
        "binding_snapshot_checked": has_binding_snapshot,
    }
    return BotInboundRequest(
        text=text,
        received_monotonic=received_monotonic,
        sender_id=sender_id,
        channel="wechat",
        message_id=message_id(payload) or None,
        conversation_id=wechat_window_conversation_id(
            chat_key=chat_key,
            group_id=group_id,
            sender_id=sender_id,
        ),
        config_key=config_key,
        config_path=config_path,
        audit_db=audit_db,
        bot_config_path=bot_config_path,
        reply_context={key: value for key, value in reply_context.items() if value},
        chat_kind=provenance.chat_kind,
        native_text=provenance.native_text,
        native_message_id=provenance.native_message_id,
        origin=provenance.origin,
        payload_sensitivity=payload_sensitivity,
    )


def _matching_binding_for_request(
    store: WechatClawbotStateStore,
    *,
    sender_id: str,
    group_id: str | None,
    chat_key: str,
) -> tuple[str, dict[str, Any]] | None:
    return store.match_binding(
        sender_id=sender_id,
        group_id=group_id,
        chat_key=chat_key,
        require_private=not bool(group_id),
        require_group=bool(group_id),
    )


def _matching_private_binding(
    store: WechatClawbotStateStore,
    *,
    sender_id: str,
    group_id: str | None,
    chat_key: str,
) -> dict[str, Any] | None:
    matched = store.match_binding(
        sender_id=sender_id,
        group_id=group_id,
        chat_key=chat_key,
        require_private=True,
    )
    return matched[1] if matched is not None else None


def poll_wechat_clawbot_once(
    *,
    base: Path,
    label: str = DEFAULT_WECHAT_CLAWBOT_LABEL,
    state_dir: str | None = None,
    config_key: str | None = None,
    config_path: str | None = None,
    bot_config_path: str | None = None,
    audit_db: str | None = None,
    allowed_senders: str | None = None,
    allowed_senders_fn: Callable[[], str | None] | None = None,
    reply_enabled: bool = True,
    max_reply_chars: int = DEFAULT_WECHAT_REPLY_MAX_CHARS,
    keepalive_interval_sec: float = 0.0,
    timeout_sec: int = 20,
    client_factory: ClientFactory = WechatClawbotClient,
    channel_service: ChannelService | None = None,
    execute_tool_fn: ExecuteToolFn | None = None,
) -> dict[str, Any]:
    # Scrub expired/terminal payloads in any existing DB BEFORE channel/state/token/client checks.
    _purge_existing_wechat_expired_replies(audit_db)
    require_inbound_channel("wechat_clawbot", bot_config_path)
    store = _state_store(base=base, label=label, state_dir=state_dir)
    state = _load_store_json(store.load_state, default={})
    bot_token = str(state.get("bot_token") or "").strip()
    if not bot_token:
        raise AgentToolError(code="STATE_ERROR", message="WeChat ClawBot bot_token is missing; run connect first")
    base_url = str(state.get("base_url") or DEFAULT_ILINK_BASE_URL).strip() or DEFAULT_ILINK_BASE_URL
    cursor_before = str(state.get("get_updates_buf") or "")
    client = client_factory(bot_token=bot_token, base_url=base_url, timeout=timeout_sec)
    current_allowlist = allowed_senders_fn or (lambda: allowed_senders)
    sender_identity = str(store.state_dir.resolve())
    outbox_retry = _retry_pending_wechat_reply(audit_db=audit_db, client=client, reply_enabled=reply_enabled,
        allowed_senders_fn=current_allowlist, config_key=config_key, config_path=config_path,
        bot_config_path=bot_config_path, transport_identity=sender_identity)
    allowed_senders = current_allowlist()
    require_inbound_channel("wechat_clawbot", bot_config_path)
    # Snapshot store bindings BEFORE get_updates so a rebind during/after pull
    # or between messages in the same batch cannot be inherited by older packets.
    pre_poll_store_bindings = _snapshot_wechat_store_bindings(store)
    if pre_poll_store_bindings is None:
        return build_response(
            tool_name="wechat_clawbot.poll_once",
            ok=False,
            data={
                "label": label,
                "update_count": 0,
                "processed_count": 0,
                "reply_count": 0,
                "cursor_present": bool(cursor_before),
                "cursor_updated": False,
                "keepalive": {"attempted": False, "reason": "binding_snapshot_failed"},
                "outbox_retry": _status_only(outbox_retry),
                "results": [],
            },
            error={
                "code": "BINDING_SNAPSHOT_FAILED",
                "message": "WeChat ClawBot pre-poll binding snapshot unavailable",
            },
        )
    response = client.get_updates(get_updates_buf=cursor_before)
    require_inbound_channel("wechat_clawbot", bot_config_path)
    provider_code = response_code(response)
    if provider_code not in (None, 0) and not response_success(response):
        return build_response(
            tool_name="wechat_clawbot.poll_once",
            ok=False,
            data={
                "label": label,
                "update_count": 0,
                "processed_count": 0,
                "reply_count": 0,
                "cursor_present": bool(cursor_before),
                "cursor_updated": False,
                "keepalive": {"attempted": False, "reason": "poll_failed"},
                "outbox_retry": _status_only(outbox_retry),
                "results": [],
            },
            error={"code": "POLL_FAILED", "message": "WeChat ClawBot getupdates failed"},
            meta={"provider_response_code": provider_code},
        )
    received_monotonic = time.monotonic()
    cursor_after = extract_first_string(response, ("get_updates_buf", "getUpdatesBuf"))
    messages = extract_messages(response)
    service = channel_service or build_wechat_clawbot_inbound_channel_service()
    binding_refresh_route = _resolve_binding_refresh_route(
        state_dir=state_dir,
        config_key=config_key,
        config_path=config_path,
    )
    batch_binding_snapshot = (
        snapshot_wechat_clawbot_binding_target(
            base=base,
            target=str(binding_refresh_route.get("target") or ""),
            notifications=_dict(binding_refresh_route.get("notifications")),
            prefetched_store_dir=store.state_dir,
            prefetched_bindings=pre_poll_store_bindings,
        )
        if bool(binding_refresh_route.get("ok"))
        else None
    )
    results: list[dict[str, Any]] = []
    processed_count = 0
    reply_count = 0

    update_count = len(messages)
    while messages:
        message = messages.pop(0)
        pre_poll_match = (
            _matching_binding_in_snapshot(store, pre_poll_store_bindings, message=message)
            if pre_poll_store_bindings is not None
            else None
        )
        pre_poll_binding_generation = (
            store.binding_generation_for_match(pre_poll_match[0], pre_poll_match[1])
            if pre_poll_match is not None
            else None
        )
        expected_binding_generation = (
            snapshot_wechat_clawbot_binding_generation_for_message(
                snapshot=batch_binding_snapshot,
                message=message,
            )
            if bool(binding_refresh_route.get("ok"))
            else None
        )
        inbound_kwargs: dict[str, Any] = {
            "base": base,
            "label": label,
            "state_dir": state_dir,
            "config_key": config_key,
            "config_path": config_path,
            "audit_db": audit_db,
            "bot_config_path": bot_config_path,
            "allowed_senders": allowed_senders,
            "received_monotonic": received_monotonic,
        }
        if pre_poll_store_bindings is not None:
            inbound_kwargs["binding_snapshot"] = (True, pre_poll_match)
        inbound_kwargs["bot_reply_options"] = {"bot_reply_enabled": reply_enabled, "max_reply_chars": max_reply_chars}
        if execute_tool_fn is not None:
            inbound_kwargs["execute_tool_fn"] = execute_tool_fn
        expired = time.monotonic() >= received_monotonic + 180
        binding_changed_before_message = _wechat_binding_generation_mismatched(
            binding_store=store,
            message=message,
            expected_binding_generation=pre_poll_binding_generation,
            enforce_binding_snapshot=pre_poll_store_bindings is not None,
        )
        typing_status = (
            {"attempted": False, "ok": True, "reason": "budget_exhausted"}
            if expired
            else (
                {"attempted": False, "ok": True, "reason": "binding_generation_mismatch"}
                if binding_changed_before_message
                else _maybe_start_typing(
                    message=message,
                    client=client,
                    allowed_senders=allowed_senders,
                    bot_config_path=bot_config_path,
                )
            )
        )
        binding_refresh: dict[str, Any] = {"attempted": False, "updated_count": 0, "reason": "not_started"}
        inbound: dict[str, Any] = {}
        data: dict[str, Any] = {}
        reply_status: dict[str, Any] = {}
        msg_ref = _opaque_reference("message", message_id(message))
        sender_ref = _opaque_reference("sender", message_user_id(message))
        try:
            require_inbound_channel("wechat_clawbot", bot_config_path)
            inbound = service.handle_inbound(WECHAT_CLAWBOT_NOTIFICATION_PROVIDER, message, **inbound_kwargs)
            data = _dict(inbound.get("data"))
            require_inbound_channel("wechat_clawbot", bot_config_path)
            binding_refresh = _refresh_bound_context_from_inbound(
                base=base,
                route=binding_refresh_route,
                message=message,
                allowed_senders=allowed_senders,
                expected_binding_generation=expected_binding_generation,
            )
            reply_status = _maybe_reply(
                message=message,
                inbound=inbound,
                client=client,
                reply_enabled=reply_enabled,
                max_reply_chars=max_reply_chars,
                audit_db=audit_db,
                allowed_senders_fn=current_allowlist, config_key=config_key, config_path=config_path,
                bot_config_path=bot_config_path, transport_identity=sender_identity,
                binding_store=store,
                expected_binding_generation=pre_poll_binding_generation,
                enforce_binding_snapshot=pre_poll_store_bindings is not None,
            )
            _record_reply_receipt(inbound=inbound, audit_db=audit_db, reply_status=reply_status)
            require_inbound_channel("wechat_clawbot", bot_config_path)
            reply_binding_refresh = _refresh_bound_context_from_reply(
                base=base,
                inbound=inbound,
                route=binding_refresh_route,
                message=message,
                reply_status=reply_status,
                allowed_senders=allowed_senders,
                expected_binding_generation=expected_binding_generation,
            )
            if bool(reply_binding_refresh.get("attempted")):
                binding_refresh = reply_binding_refresh
        finally:
            stop_status = _maybe_stop_typing(message=message, client=client, typing_status=typing_status, bot_config_path=bot_config_path)
            typing_status = {**typing_status, "stop": stop_status}
            message = {}
        if data.get("kind") == "message":
            processed_count += 1
        if bool(reply_status.get("attempted")) and bool(reply_status.get("ok")):
            reply_count += 1
        typing_public = {key: value for key, value in typing_status.items() if key != "typing_ticket"}
        results.append(
            {
                "message_ref": msg_ref,
                "sender_ref": sender_ref,
                "kind": data.get("kind") or "unknown",
                "ok": bool(inbound.get("ok", False)),
                "inbound": _public_inbound_summary(inbound),
                "reply": _status_only(reply_status),
                "binding_refresh": _status_only(binding_refresh),
                "typing": _status_only(typing_public),
            }
        )
        inbound = {}
        data = {}

    keepalive_status = _maybe_keepalive_bound_context(
        store=store,
        state=state,
        client=client,
        interval_sec=keepalive_interval_sec,
        bot_config_path=bot_config_path,
    )
    keepalive_state_changed = bool(keepalive_status.pop("_state_changed", False))

    cursor_updated = False
    state_changed = False
    if cursor_after:
        state["get_updates_buf"] = cursor_after
        state["updated_at_utc"] = utc_now()
        state_changed = True
        cursor_updated = cursor_after != cursor_before
    if state_changed or keepalive_state_changed:
        store.save_state(state)

    all_ok = all(bool(item.get("ok")) and bool(_dict(item.get("reply")).get("ok", True)) for item in results)
    return build_response(
        tool_name="wechat_clawbot.poll_once",
        ok=all_ok,
        data={
            "label": label,
            "update_count": update_count,
            "processed_count": processed_count,
            "reply_count": reply_count,
            "cursor_present": bool(cursor_after or cursor_before),
            "cursor_updated": cursor_updated,
            "keepalive": _status_only(keepalive_status),
            "outbox_retry": _status_only(outbox_retry),
            "results": results,
        },
        error=None if all_ok else {"code": "INBOUND_PROCESSING_FAILED", "message": "one or more WeChat ClawBot inbound messages failed"},
        meta={"provider_response_code": response_code(response)},
    )


def _resolve_binding_refresh_route(
    *,
    state_dir: str | None,
    config_key: str | None,
    config_path: str | None,
) -> dict[str, Any]:
    from src.application.notification_delivery_route import resolve_notification_delivery_route

    try:
        _loaded_path, cfg = load_runtime_config(
            config_key=config_key,
            config_path=config_path,
            require_identity=False,
        )
        route = resolve_notification_delivery_route(config=cfg)
    except Exception as exc:
        return {
            "ok": False,
            "provider": None,
            "target": None,
            "notifications": {"wechat_clawbot_state_dir": state_dir} if state_dir else {},
            "reason": "notification_route_unavailable",
            "error_code": type(exc).__name__,
        }
    notifications = route.get("notifications") if isinstance(route.get("notifications"), dict) else {}
    notifications = dict(notifications)
    if state_dir:
        notifications["wechat_clawbot_state_dir"] = state_dir
    provider = str(route.get("provider") or "").strip()
    target = str(route.get("target") or "").strip()
    if provider != WECHAT_CLAWBOT_NOTIFICATION_PROVIDER:
        return {
            "ok": False,
            "provider": provider or None,
            "target": target or None,
            "notifications": notifications,
            "reason": "notification_route_not_wechat_clawbot",
        }
    if not target:
        return {
            "ok": False,
            "provider": provider,
            "target": None,
            "notifications": notifications,
            "reason": "notification_route_target_missing",
        }
    return {
        "ok": True,
        "provider": provider,
        "target": target,
        "notifications": notifications,
        "reason": "notification_route_ready",
    }


def _refresh_bound_context_from_reply(
    *,
    base: Path,
    inbound: dict[str, Any],
    route: dict[str, Any],
    message: dict[str, Any],
    reply_status: dict[str, Any],
    allowed_senders: str | None,
    expected_binding_generation: str | None = None,
) -> dict[str, Any]:
    if not (bool(reply_status.get("attempted")) and bool(reply_status.get("ok"))):
        return {"attempted": False, "updated_count": 0, "reason": "reply_not_successful"}
    sender_id = message_user_id(message)
    sender_decision = check_sender_allowed(channel="wechat", sender_id=sender_id or "", allowed_senders=allowed_senders)
    if not sender_decision.allowed:
        return {"attempted": False, "updated_count": 0, "reason": sender_decision.reason}
    if not bool(inbound.get("ok")):
        return {"attempted": False, "updated_count": 0, "reason": "inbound_not_successful"}
    if not bool(route.get("ok")):
        return {
            "attempted": False,
            "updated_count": 0,
            "reason": str(route.get("reason") or "notification_route_unavailable"),
            **({"error_code": route.get("error_code")} if route.get("error_code") else {}),
        }
    try:
        return refresh_wechat_clawbot_binding_from_reply(
            base=base,
            target=str(route.get("target") or ""),
            message=message,
            reply_status=reply_status,
            notifications=_dict(route.get("notifications")),
            expected_binding_generation=expected_binding_generation,
        )
    except Exception as exc:
        LOG.warning("failed to refresh WeChat ClawBot binding context from successful reply", exc_info=True)
        return {
            "attempted": True,
            "updated_count": 0,
            "reason": "refresh_failed",
            "error_code": type(exc).__name__,
        }


def _refresh_bound_context_from_inbound(
    *,
    base: Path,
    route: dict[str, Any],
    message: dict[str, Any],
    allowed_senders: str | None,
    expected_binding_generation: str | None = None,
) -> dict[str, Any]:
    sender_id = message_user_id(message)
    sender_decision = check_sender_allowed(channel="wechat", sender_id=sender_id or "", allowed_senders=allowed_senders)
    if not sender_decision.allowed:
        return {"attempted": False, "updated_count": 0, "reason": sender_decision.reason}
    if not bool(route.get("ok")):
        return {
            "attempted": False,
            "updated_count": 0,
            "reason": str(route.get("reason") or "notification_route_unavailable"),
            **({"error_code": route.get("error_code")} if route.get("error_code") else {}),
        }
    try:
        return refresh_wechat_clawbot_binding_from_inbound_message(
            base=base,
            target=str(route.get("target") or ""),
            message=message,
            notifications=_dict(route.get("notifications")),
            expected_binding_generation=expected_binding_generation,
        )
    except Exception as exc:
        LOG.warning("failed to refresh WeChat ClawBot binding context from inbound message", exc_info=True)
        return {
            "attempted": True,
            "updated_count": 0,
            "reason": "refresh_failed",
            "error_code": type(exc).__name__,
        }


def serve_wechat_clawbot(
    settings: WechatClawbotServeSettings,
    *,
    poll_once_fn: Callable[..., dict[str, Any]] = poll_wechat_clawbot_once,
    sleep_fn: Callable[[float], Any] = time.sleep,
    lock_path: str | os.PathLike[str] | None = None,
    stop_after_batches: int | None = None,
) -> None:
    _purge_existing_wechat_expired_replies(settings.audit_db)
    require_inbound_channel("wechat_clawbot", settings.bot_config_path)
    settings.validate_for_serve()
    batches = 0
    with _single_instance_lock(lock_path):
        while True:
            try:
                _purge_existing_wechat_expired_replies(settings.audit_db)
                require_inbound_channel("wechat_clawbot", settings.bot_config_path)
                result = poll_once_fn(
                    base=settings.base,
                    label=settings.label,
                    state_dir=settings.state_dir,
                    config_key=settings.config_key,
                    config_path=settings.config_path,
                    bot_config_path=settings.bot_config_path,
                    audit_db=settings.audit_db,
                    allowed_senders=settings.allowed_senders,
                    allowed_senders_fn=settings.allowed_senders_fn,
                    reply_enabled=settings.reply_enabled,
                    max_reply_chars=settings.max_reply_chars,
                    keepalive_interval_sec=settings.keepalive_interval_sec,
                    timeout_sec=settings.timeout_sec,
                )
                if result.get("ok") is False:
                    LOG.error("failed to process WeChat ClawBot inbound batch")
            except Exception:
                LOG.exception("failed to process WeChat ClawBot inbound batch")
            finally:
                result = None
            batches += 1
            if stop_after_batches is not None and batches >= stop_after_batches:
                return
            sleep_fn(settings.poll_interval_sec)


def _maybe_keepalive_bound_context(
    *,
    store: WechatClawbotStateStore,
    state: dict[str, Any],
    client: WechatClawbotClient,
    interval_sec: float,
    bot_config_path: str | None = None,
) -> dict[str, Any]:
    try:
        require_inbound_channel("wechat_clawbot", bot_config_path)
    except AgentToolError as exc:
        return {"attempted": False, "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
    interval = max(0.0, float(interval_sec or 0.0))
    if interval <= 0:
        return {"attempted": False, "ok": True, "reason": "disabled"}

    previous = _dict(state.get("keepalive"))
    now = datetime.now(timezone.utc)
    last_attempt = _parse_utc_datetime(previous.get("last_attempt_at_utc"))
    if last_attempt is not None and (now - last_attempt).total_seconds() < interval:
        return {
            "attempted": False,
            "ok": True,
            "reason": "throttled",
            "last_attempt_at_utc": previous.get("last_attempt_at_utc"),
            "binding_count": previous.get("binding_count"),
        }

    try:
        payload = _load_store_json(store.load_bindings, default={"bindings": {}})
        bindings = payload.get("bindings") if isinstance(payload.get("bindings"), dict) else {}
    except Exception as exc:
        return _record_keepalive_state(
            state=state,
            previous=previous,
            now=now,
            ok=False,
            reason="bindings_unavailable",
            binding_count=0,
            ok_count=0,
            failed_bindings=(),
            error=type(exc).__name__,
        )

    targets: list[tuple[str, str, str]] = []
    for name, value in sorted(bindings.items(), key=lambda item: str(item[0])):
        binding = _dict(value)
        to_user_id = _first_text(binding.get("to_user_id"))
        context_token = _first_text(binding.get("context_token"))
        if to_user_id and context_token:
            targets.append((str(name), to_user_id, context_token))
    if not targets:
        return {"attempted": False, "ok": True, "reason": "no_bound_context", "binding_count": 0}

    ok_count = 0
    failures: list[str] = []
    last_error: str | None = None
    for name, to_user_id, context_token in targets:
        try:
            require_inbound_channel("wechat_clawbot", bot_config_path)
            response = client.get_config(ilink_user_id=to_user_id, context_token=context_token)
            if response_success(response):
                ok_count += 1
                continue
            failures.append(name)
            last_error = f"{name}: provider_response_code={response_code(response)}"
        except AgentToolError as exc:
            return {"attempted": bool(ok_count or failures), "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
        except Exception as exc:
            failures.append(name)
            last_error = f"{name}: {type(exc).__name__}"

    ok = not failures
    return _record_keepalive_state(
        state=state,
        previous=previous,
        now=now,
        ok=ok,
        reason="ok" if ok else "failed",
        binding_count=len(targets),
        ok_count=ok_count,
        failed_bindings=tuple(failures),
        error=last_error,
    )


def _record_keepalive_state(
    *,
    state: dict[str, Any],
    previous: dict[str, Any],
    now: datetime,
    ok: bool,
    reason: str,
    binding_count: int,
    ok_count: int,
    failed_bindings: tuple[str, ...],
    error: str | None,
) -> dict[str, Any]:
    now_text = now.isoformat()
    saved = dict(previous)
    saved.update(
        {
            "last_attempt_at_utc": now_text,
            "last_ok": bool(ok),
            "last_reason": reason,
            "binding_count": int(binding_count),
            "ok_count": int(ok_count),
        }
    )
    if ok:
        saved["last_success_at_utc"] = now_text
        saved.pop("last_error", None)
        saved.pop("failed_bindings", None)
    else:
        if error:
            saved["last_error"] = error
        if failed_bindings:
            saved["failed_bindings"] = list(failed_bindings)
    state["keepalive"] = saved

    out: dict[str, Any] = {
        "attempted": True,
        "ok": bool(ok),
        "reason": reason,
        "binding_count": int(binding_count),
        "ok_count": int(ok_count),
        "last_attempt_at_utc": now_text,
        "_state_changed": True,
    }
    if failed_bindings:
        out["failed_bindings"] = list(failed_bindings)
    if error:
        out["error_code"] = error
    return out


def _status_only(payload: Any) -> dict[str, Any]:
    source = _dict(payload)
    allowed = {
        "attempted",
        "ok",
        "send_ok",
        "reason",
        "error_code",
        "provider_response_code",
        "message_id",
        "outbound_message_id",
        "delivery_key",
        "binding_count",
        "ok_count",
        "updated_count",
        "last_attempt_at_utc",
    }
    out = {key: source.get(key) for key in allowed if source.get(key) is not None}
    if isinstance(source.get("stop"), dict):
        out["stop"] = _status_only(source["stop"])
    return out


def _opaque_reference(kind: str, value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return f"{kind}:sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _maybe_start_typing(
    *,
    message: dict[str, Any],
    client: WechatClawbotClient,
    allowed_senders: str | None,
    bot_config_path: str | None = None,
) -> dict[str, Any]:
    to_user_id = message_user_id(message)
    context_token = message_context_token(message)
    if not to_user_id or not context_token:
        return {"attempted": False, "ok": True, "reason": "missing_context"}
    sender_decision = check_sender_allowed(channel="wechat", sender_id=to_user_id, allowed_senders=allowed_senders)
    if not sender_decision.allowed:
        return {"attempted": False, "ok": True, "reason": sender_decision.reason}
    try:
        require_inbound_channel("wechat_clawbot", bot_config_path)
        config_response = client.get_config(ilink_user_id=to_user_id, context_token=context_token)
        typing_ticket = extract_first_string(config_response, ("typing_ticket", "typingTicket"))
        if not typing_ticket:
            return {
                "attempted": True,
                "ok": False,
                "reason": "missing_typing_ticket",
            }
        require_inbound_channel("wechat_clawbot", bot_config_path)
        typing_response = client.send_typing(ilink_user_id=to_user_id, typing_ticket=typing_ticket, status=1)
    except AgentToolError as exc:
        return {"attempted": False, "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
    except Exception as exc:
        return {
            "attempted": True,
            "ok": False,
            "reason": "typing_failed",
            "error_code": type(exc).__name__,
        }
    return {
        "attempted": True,
        "ok": response_success(typing_response),
        "reason": "typing_started" if response_success(typing_response) else "typing_failed",
        "typing_ticket": typing_ticket,
    }


def _maybe_stop_typing(
    *,
    message: dict[str, Any],
    client: WechatClawbotClient,
    typing_status: dict[str, Any],
    bot_config_path: str | None = None,
) -> dict[str, Any]:
    if not (typing_status.get("attempted") and typing_status.get("typing_ticket")):
        return {"attempted": False, "ok": True, "reason": "not_started"}
    to_user_id = message_user_id(message)
    if not to_user_id:
        return {"attempted": False, "ok": True, "reason": "missing_user_id"}
    try:
        require_inbound_channel("wechat_clawbot", bot_config_path)
        response = client.send_typing(
            ilink_user_id=to_user_id,
            typing_ticket=str(typing_status.get("typing_ticket") or ""),
            status=2,
        )
    except AgentToolError as exc:
        return {"attempted": False, "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
    except Exception as exc:
        return {
            "attempted": True,
            "ok": False,
            "reason": "typing_cancel_failed",
            "error_code": type(exc).__name__,
        }
    return {
        "attempted": True,
        "ok": response_success(response),
        "reason": "typing_cancelled" if response_success(response) else "typing_cancel_failed",
    }


class _WechatReplySendBlockedError(ValueError):
    def __init__(
        self,
        reason: str,
        *,
        retryable: bool = False,
        error_code: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = bool(retryable)
        self.error_code = error_code


def _verify_wechat_reply_send_ready(
    *,
    outbox: BotHostStore | None,
    delivery_key: str | None,
    record: dict[str, Any] | None,
) -> None:
    expiry_dt = (
        effective_reply_payload_expiry(
            created_at=record.get("created_at"),
            payload_expires_at=record.get("payload_expires_at"),
            status=str(record.get("status") or ""),
            reply_route=str(record.get("reply_route") or DETERMINISTIC_REPLY_ROUTE),
        )
        if record is not None
        else None
    )
    now_dt = datetime.now(timezone.utc)
    deadline_monotonic = (
        time.monotonic() + (expiry_dt - now_dt).total_seconds()
        if expiry_dt is not None
        else None
    )

    def _check_local_deadline() -> None:
        if expiry_dt is not None and (
            datetime.now(timezone.utc) >= expiry_dt
            or (deadline_monotonic is not None and time.monotonic() >= deadline_monotonic)
        ):
            raise _WechatReplySendBlockedError("reply_payload_expired")

    _check_local_deadline()
    if outbox is not None and delivery_key:
        try:
            ready, reason = outbox.verify_reply_claim_ready(
                delivery_key,
                attempt_count=record.get("attempt_count") if record is not None else None,
            )
        except sqlite3.OperationalError as exc:
            _check_local_deadline()
            raise _WechatReplySendBlockedError(
                "reply_claim_check_unavailable",
                retryable=True,
                error_code=type(exc).__name__,
            ) from exc
        if not ready:
            raise _WechatReplySendBlockedError(reason or "reply_claim_superseded")
    _check_local_deadline()


def _reply_settlement_status(status: dict[str, Any], *, settled: bool) -> dict[str, Any]:
    """Preserve the client result when a superseded claim cannot settle locally."""
    if settled:
        return status
    return {**status, "send_ok": bool(status.get("ok")), "ok": False, "reason": "claim_superseded"}


def _snapshot_wechat_store_bindings(store: WechatClawbotStateStore) -> dict[str, Any] | None:
    try:
        return store.load_bindings(default={"bindings": {}})
    except Exception:
        return None


def _matching_binding_in_snapshot(
    store: WechatClawbotStateStore,
    bindings_payload: dict[str, Any],
    *,
    message: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    sender_id = message_user_id(message)
    if not sender_id:
        return None
    group_id = message_group_id(message) or None
    chat_key = message_chat_key(message)
    return store.match_binding_in_payload(
        bindings_payload,
        sender_id=sender_id,
        group_id=group_id,
        chat_key=chat_key,
        require_private=not bool(group_id),
        require_group=bool(group_id),
    )


def _verify_wechat_binding_generation_unchanged(
    *,
    binding_store: WechatClawbotStateStore | None,
    message: dict[str, Any],
    expected_binding_generation: str | None,
    enforce_binding_snapshot: bool,
) -> None:
    if not enforce_binding_snapshot or binding_store is None:
        return
    sender_id = message_user_id(message)
    if not sender_id:
        return
    group_id = message_group_id(message) or None
    chat_key = message_chat_key(message)
    try:
        live_generation = binding_store.resolve_binding_generation(
            sender_id=sender_id,
            group_id=group_id,
            chat_key=chat_key,
            require_private=not bool(group_id),
            require_group=bool(group_id),
            propagate_io_error=True,
        )
    except OSError as exc:
        is_temp = not isinstance(exc, FileNotFoundError)
        raise ReplyAuthorizationError(
            "wechat binding state temporarily unavailable" if is_temp else "wechat binding state unavailable",
            revoked=not is_temp,
        ) from exc
    if live_generation != expected_binding_generation:
        raise ReplyAuthorizationError("wechat binding generation changed", revoked=True)


def _wechat_binding_generation_mismatched(
    *,
    binding_store: WechatClawbotStateStore | None,
    message: dict[str, Any],
    expected_binding_generation: str | None,
    enforce_binding_snapshot: bool,
) -> bool:
    try:
        _verify_wechat_binding_generation_unchanged(
            binding_store=binding_store,
            message=message,
            expected_binding_generation=expected_binding_generation,
            enforce_binding_snapshot=enforce_binding_snapshot,
        )
    except ReplyAuthorizationError:
        return True
    return False


def _maybe_reply(
    *,
    message: dict[str, Any],
    inbound: dict[str, Any],
    client: WechatClawbotClient,
    reply_enabled: bool,
    max_reply_chars: int,
    audit_db: str | None = None,
    allowed_senders_fn: Callable[[], str | None] | None = None,
    config_key: str | None = None, config_path: str | None = None,
    bot_config_path: str | None = None, transport_identity: str | None = None,
    binding_store: WechatClawbotStateStore | None = None,
    expected_binding_generation: str | None = None,
    enforce_binding_snapshot: bool = False,
) -> dict[str, Any]:
    try:
        require_inbound_channel("wechat_clawbot", bot_config_path)
    except AgentToolError as exc:
        return {"attempted": False, "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
    decision = decide_inbound_reply(
        inbound,
        reply_enabled=reply_enabled,
        max_reply_chars=max_reply_chars,
        permission_denied_message_fn=permission_denied_message,
    )
    if not decision.should_send:
        return decision.status
    to_user_id = message_user_id(message)
    context_token = message_context_token(message)
    if not to_user_id or not context_token:
        return {"attempted": True, "ok": False, "reason": "missing_reply_context"}
    reply_route = _wechat_inbound_reply_route(decision.inbound_result)
    if reply_route != ANALYSIS_REPLY_ROUTE:
        try:
            _verify_wechat_binding_generation_unchanged(
                binding_store=binding_store,
                message=message,
                expected_binding_generation=expected_binding_generation,
                enforce_binding_snapshot=enforce_binding_snapshot,
            )
        except ReplyAuthorizationError as blocked:
            if blocked.revoked:
                return {
                    "attempted": False,
                    "ok": False,
                    "reason": "authorization_blocked",
                    **({"error_code": blocked.error_code} if blocked.error_code else {}),
                }

    def _authorize_reply(record: dict[str, Any], live: bool) -> None:
        check_reply_authorization(
            record,
            channel="wechat",
            current_allowed_senders=allowed_senders_fn or (lambda: None),
            config_key=config_key,
            config_path=config_path,
            bot_config_path=bot_config_path,
            transport_identity=transport_identity,
            allow_unscoped=live,
        )
        _verify_wechat_binding_generation_unchanged(
            binding_store=binding_store,
            message=message,
            expected_binding_generation=expected_binding_generation,
            enforce_binding_snapshot=enforce_binding_snapshot,
        )

    outbox, delivery_key, outbox_state, claimed = _prepare_reply_outbox(
        audit_db=audit_db,
        command_id=_inbound_command_id(decision.inbound_result),
        message=message,
        text=decision.text,
        reply_route=reply_route,
        authorization_check=_authorize_reply,
    )
    if outbox_state is not None:
        return outbox_state
    if claimed is not None:
        frozen = verify_reply_payload_integrity(claimed.get("payload_json"), claimed.get("payload_sha256"))
        if frozen is None:
            if outbox is not None and delivery_key:
                outbox.mark_reply_failed(
                    delivery_key,
                    error="reply_payload_integrity_failed",
                    retryable=False,
                    attempt_count=claimed["attempt_count"],
                )
            return {
                "attempted": False,
                "ok": False,
                "reason": "reply_payload_integrity_failed",
                "delivery_key": delivery_key,
            }
    else:
        frozen = {}
    attempt_count = claimed["attempt_count"] if claimed is not None else None
    is_analysis = reply_route == ANALYSIS_REPLY_ROUTE or (
        claimed is not None and claimed.get("reply_route") == ANALYSIS_REPLY_ROUTE
    )
    settled = True
    try:
        if outbox is not None and delivery_key:
            record = claimed or {}
            check_reply_authorization(record, channel="wechat",
                current_allowed_senders=allowed_senders_fn or (lambda: None), config_key=config_key,
                config_path=config_path, bot_config_path=bot_config_path, transport_identity=transport_identity,
                allow_unscoped=bool(record.get("live_unscoped")))
        _verify_wechat_binding_generation_unchanged(
            binding_store=binding_store,
            message=message,
            expected_binding_generation=expected_binding_generation,
            enforce_binding_snapshot=enforce_binding_snapshot,
        )
        try:
            require_inbound_channel("wechat_clawbot", bot_config_path)
        except AgentToolError as exc:
            raise ReplyAuthorizationError("reply channel unavailable", error_code=exc.code, revoked=False) from exc
        _verify_wechat_reply_send_ready(outbox=outbox, delivery_key=delivery_key, record=claimed)
        api_response = client.send_text_message(
            to_user_id=frozen.get("to_user_id", to_user_id),
            context_token=frozen.get("context_token", context_token),
            text=frozen.get("text", decision.text),
            group_id=frozen.get("group_id", message_group_id(message) or None),
            client_id=_outbox_client_id(delivery_key),
        )
    except _WechatReplySendBlockedError as blocked:
        if outbox is not None and delivery_key:
            settled = outbox.mark_reply_failed(
                delivery_key,
                error=blocked.reason,
                retryable=blocked.retryable,
                retry_after_seconds=0 if blocked.retryable else 30,
                attempt_count=attempt_count,
                delivery_unknown=False,
            )
        return _reply_settlement_status(
            {
                "attempted": False,
                "ok": False,
                "reason": blocked.reason,
                "delivery_key": delivery_key,
                **({"error_code": blocked.error_code} if blocked.error_code else {}),
            },
            settled=settled,
        )
    except ReplyAuthorizationError as blocked:
        if outbox is not None and delivery_key:
            revoke_now = is_analysis and blocked.revoked
            settled = outbox.mark_reply_failed(
                delivery_key,
                error="authorization_revoked" if revoke_now else "authorization_blocked",
                retryable=not revoke_now,
                attempt_count=attempt_count,
            )
        return _reply_settlement_status(
            {"attempted": False, "ok": False, "reason": "authorization_blocked", "delivery_key": delivery_key,
             **({"error_code": blocked.error_code} if blocked.error_code else {})}, settled=settled,
        )
    except Exception as exc:
        if outbox is not None and delivery_key:
            settled = outbox.mark_reply_failed(
                delivery_key,
                error=type(exc).__name__,
                retryable=not is_analysis,
                attempt_count=attempt_count,
                delivery_unknown=is_analysis,
            )
        return _reply_settlement_status({
            "attempted": True,
            "ok": False,
            "reason": "reply_delivery_unknown" if is_analysis else "reply_failed",
            "error_code": type(exc).__name__,
        }, settled=settled)
    outbound_message_id = response_message_id(api_response)
    ok = response_success(api_response)
    if outbox is not None and delivery_key:
        if ok:
            settled = outbox.mark_reply_delivered(delivery_key, attempt_count=attempt_count)
        else:
            unknown_outcome = is_analysis and response_code(api_response) is None
            settled = outbox.mark_reply_failed(
                delivery_key,
                error="channel returned an unsuccessful response",
                retryable=not is_analysis,
                attempt_count=attempt_count,
                delivery_unknown=unknown_outcome,
            )
    return _reply_settlement_status({
        "attempted": True,
        "ok": ok,
        "reason": decision.send_reason if ok else "reply_failed",
        "message_id": outbound_message_id,
        "outbound_message_id": outbound_message_id,
        "provider_response_code": response_code(api_response),
        **({"delivery_key": delivery_key} if delivery_key else {}),
    }, settled=settled)


def _prepare_reply_outbox(
    *,
    audit_db: str | None,
    command_id: str | None,
    message: dict[str, Any],
    text: str,
    authorization_check: Callable[[dict[str, Any], bool], None],
    reply_route: str = DETERMINISTIC_REPLY_ROUTE,
) -> tuple[BotHostStore | None, str | None, dict[str, Any] | None, dict[str, Any] | None]:
    key_source = str(command_id or message_id(message) or "").strip()
    if not key_source:
        return None, None, None, None
    delivery_key = f"wechat:{key_source}"
    store = BotHostStore(InboundAuditStore(audit_db).path)
    try:
        record = store.enqueue_reply(
            delivery_key=delivery_key,
            channel="wechat",
            authorization=InboundAuditStore(audit_db).replay_authorization(command_id) if command_id else None,
            payload={
                "to_user_id": message_user_id(message),
                "context_token": message_context_token(message),
                "group_id": message_group_id(message) or None,
                "chat_key": message_chat_key(message) or None,
                "text": text,
            },
            reply_route=reply_route,
        )
    except ReplyPayloadConflictError:
        return store, delivery_key, {
            "attempted": False,
            "ok": False,
            "reason": "reply_payload_conflict",
            "error_code": "REPLY_PAYLOAD_CONFLICT",
            "delivery_key": delivery_key,
        }, None
    status = str(record.get("status") or "")
    if status == "delivered":
        return store, delivery_key, {
            "attempted": False,
            "ok": True,
            "reason": "idempotent_replay",
            "delivery_key": delivery_key,
        }, None
    live = bool(record.get("enqueued_new"))
    claimed = store.claim_reply(delivery_key=delivery_key,
        authorize=reply_authorization_predicate(lambda row: authorization_check(row, live)))
    if claimed is not None and claimed.get("authorization_blocked"):
        return store, delivery_key, {"attempted": False, "ok": False, "reason": "authorization_blocked",
                                     "delivery_key": delivery_key}, None
    if claimed is None:
        return store, delivery_key, {
            "attempted": False,
            "ok": status not in {"terminal_failed", "delivery_unknown"},
            "reason": (
                "reply_delivery_unknown"
                if status == "delivery_unknown"
                else ("reply_pending" if status != "terminal_failed" else "reply_terminal_failed")
            ),
            "delivery_key": delivery_key,
        }, None
    return store, delivery_key, None, {**claimed, "live_unscoped": live}


def _wechat_inbound_reply_route(inbound_result: dict[str, Any]) -> str:
    meta = _dict(inbound_result.get("meta"))
    if str(meta.get("reply_route") or "").strip() == ANALYSIS_REPLY_ROUTE:
        return ANALYSIS_REPLY_ROUTE
    if str(meta.get("sensitivity") or "").strip() not in ("", "none"):
        return ANALYSIS_REPLY_ROUTE
    route = str(inbound_result.get("render_route") or "").strip()
    if route.startswith("analysis"):
        return ANALYSIS_REPLY_ROUTE
    bot_cfg = _dict(meta.get("bot", meta.get("assistant")))
    if str(bot_cfg.get("route") or "").strip().startswith("analysis"):
        return ANALYSIS_REPLY_ROUTE
    data = _dict(inbound_result.get("data"))
    decision = _dict(data.get("decision"))
    if str(decision.get("reason") or "").strip().startswith("analysis_"):
        return ANALYSIS_REPLY_ROUTE
    return DETERMINISTIC_REPLY_ROUTE


def purge_existing_wechat_expired_replies(
    audit_db: str | None = None,
    *,
    repo_root: str | Path | None = None,
) -> int:
    target = resolve_audit_db_path(audit_db, repo_root=repo_root)
    return purge_existing_expired_replies(target)


def _purge_existing_wechat_expired_replies(audit_db: str | None) -> None:
    target = private_path(audit_db) if audit_db else default_audit_db_path()
    purge_existing_expired_replies(target)


def _retry_pending_wechat_reply(
    *,
    audit_db: str | None,
    client: WechatClawbotClient,
    reply_enabled: bool = True,
    allowed_senders_fn: Callable[[], str | None] | None = None,
    config_key: str | None = None, config_path: str | None = None,
    bot_config_path: str | None = None, transport_identity: str | None = None,
) -> dict[str, Any]:
    # Decouple expired/terminal payload scrubbing from send switches and channel checks.
    _purge_existing_wechat_expired_replies(audit_db)
    try:
        require_inbound_channel("wechat_clawbot", bot_config_path)
    except AgentToolError as exc:
        return {"attempted": False, "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
    if not reply_enabled:
        return {"attempted": False, "ok": True, "reason": "reply_disabled"}

    def authorize(record: dict[str, Any]) -> None:
        check_reply_authorization(record, channel="wechat", current_allowed_senders=allowed_senders_fn or (lambda: None),
            config_key=config_key, config_path=config_path, bot_config_path=bot_config_path,
            transport_identity=transport_identity)

    store = BotHostStore(InboundAuditStore(audit_db).path)
    record = store.claim_reply(channel="wechat", authorize=reply_authorization_predicate(authorize))
    if record is None:
        return {"attempted": False, "reason": "outbox_empty"}
    delivery_key = str(record.get("delivery_key") or "")
    if record.get("authorization_blocked"):
        return {"attempted": False, "ok": False, "reason": "authorization_blocked", "delivery_key": delivery_key}
    is_analysis = record.get("reply_route") == ANALYSIS_REPLY_ROUTE
    payload = verify_reply_payload_integrity(record.get("payload_json"), record.get("payload_sha256"))
    if payload is None:
        settled = store.mark_reply_failed(
            delivery_key,
            error="reply_payload_integrity_failed",
            retryable=False,
            attempt_count=record["attempt_count"],
        )
        return _reply_settlement_status(
            {"attempted": False, "ok": False, "reason": "reply_payload_integrity_failed", "delivery_key": delivery_key},
            settled=settled,
        )
    try:
        authorize(record)
        _verify_wechat_reply_send_ready(outbox=store, delivery_key=delivery_key, record=record)
        api_response = client.send_text_message(
            to_user_id=str(payload.get("to_user_id") or ""),
            context_token=str(payload.get("context_token") or ""),
            text=str(payload.get("text") or ""),
            group_id=str(payload.get("group_id") or "").strip() or None,
            client_id=_outbox_client_id(delivery_key),
        )
        ok = response_success(api_response)
    except _WechatReplySendBlockedError as blocked:
        settled = store.mark_reply_failed(
            delivery_key,
            error=blocked.reason,
            retryable=blocked.retryable,
            retry_after_seconds=0 if blocked.retryable else 30,
            attempt_count=record["attempt_count"],
            delivery_unknown=False,
        )
        return _reply_settlement_status(
            {
                "attempted": False,
                "ok": False,
                "reason": blocked.reason,
                "delivery_key": delivery_key,
                **({"error_code": blocked.error_code} if blocked.error_code else {}),
            },
            settled=settled,
        )
    except ReplyAuthorizationError as blocked:
        revoke_now = is_analysis and blocked.revoked
        settled = store.mark_reply_failed(
            delivery_key,
            error="authorization_revoked" if revoke_now else "authorization_blocked",
            retryable=not revoke_now,
            attempt_count=record["attempt_count"],
        )
        return _reply_settlement_status(
            {"attempted": False, "ok": False, "reason": "authorization_blocked", "delivery_key": delivery_key,
             **({"error_code": blocked.error_code} if blocked.error_code else {})}, settled=settled,
        )
    except Exception as exc:
        settled = store.mark_reply_failed(
            delivery_key,
            error=type(exc).__name__,
            retryable=not is_analysis,
            attempt_count=record["attempt_count"],
            delivery_unknown=is_analysis,
        )
        return _reply_settlement_status(
            {
                "attempted": True,
                "ok": False,
                "reason": "reply_delivery_unknown" if is_analysis else "reply_failed",
                "delivery_key": delivery_key,
            },
            settled=settled,
        )
    if ok:
        settled = store.mark_reply_delivered(delivery_key, attempt_count=record["attempt_count"])
    else:
        unknown_outcome = is_analysis and response_code(api_response) is None
        settled = store.mark_reply_failed(
            delivery_key,
            error="channel returned an unsuccessful response",
            retryable=not is_analysis,
            attempt_count=record["attempt_count"],
            delivery_unknown=unknown_outcome,
        )
    return _reply_settlement_status({
        "attempted": True,
        "ok": ok,
        "reason": "sent" if ok else "reply_failed",
        "delivery_key": delivery_key,
    }, settled=settled)


def _outbox_client_id(delivery_key: str | None) -> str | None:
    key = str(delivery_key or "").strip()
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32] if key else None


def _record_reply_receipt(
    *,
    inbound: dict[str, Any],
    audit_db: str | None,
    reply_status: dict[str, Any],
) -> None:
    if not bool(reply_status.get("attempted")):
        return
    data = _inbound_message_data(inbound)
    if data is None:
        return
    command_id = _inbound_command_id(_inbound_message_result(data))
    if not command_id:
        return
    receipt = _reply_receipt_payload(data=data, reply_status=reply_status)
    if not receipt:
        return
    if not bool(reply_status.get("ok")):
        LOG.warning("WeChat ClawBot reply failed: reason=%s", receipt.get("reason") or "unknown")
    try:
        InboundAuditStore(audit_db).merge_response_data(
            command_id=command_id,
            data={"reply": receipt},
        )
    except Exception:
        LOG.warning("failed to persist WeChat ClawBot reply receipt to inbound audit", exc_info=True)


def _reply_receipt_payload(*, data: dict[str, Any], reply_status: dict[str, Any]) -> dict[str, Any]:
    request = _dict(data.get("request"))
    outbound_message_id = _first_text(
        reply_status.get("outbound_message_id"),
        reply_status.get("message_id"),
    )
    receipt: dict[str, Any] = {
        "schema_version": "wechat-clawbot-reply-receipt-v1",
        "attempted": bool(reply_status.get("attempted")),
        "ok": bool(reply_status.get("ok")),
        "reason": _first_text(reply_status.get("reason")),
        "channel": _first_text(request.get("channel"), "wechat"),
        "provider": WECHAT_CLAWBOT_NOTIFICATION_PROVIDER,
        "message_id": outbound_message_id,
        "outbound_message_id": outbound_message_id,
    }
    if "send_ok" in reply_status:
        receipt["send_ok"] = bool(reply_status["send_ok"])
    if outbound_message_id and bool(reply_status.get("ok")):
        receipt["delivery_confirmed"] = True
    error_code = _first_text(reply_status.get("error_code"))
    if error_code:
        receipt["error_code"] = error_code
    provider_response_code = reply_status.get("provider_response_code")
    if isinstance(provider_response_code, int):
        receipt["provider_response_code"] = provider_response_code
    return {key: value for key, value in receipt.items() if value is not None}


def _bot_settings(*, bot_config_path: str | None = None) -> Any:
    from src.application.bot.control.config_loader import load_bot_config
    from src.application.bot.control.settings import BotSettings

    explicit = bool(bot_config_path is not None and str(bot_config_path).strip())
    _path, bot_cfg = load_bot_config(config_path=bot_config_path, missing_ok=not explicit)
    if bot_cfg:
        configured = BotSettings.from_runtime_config(bot_cfg)
        return BotSettings(
            enabled=configured.enabled,
            context_window_messages=configured.context_window_messages,
            default_market_scope=configured.default_market_scope,
            llm=configured.llm,
        )
    return BotSettings()


def _normalize_config_key(value: str | None) -> str | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text not in {"us", "hk"}:
        raise AgentToolError(code="CONFIG_ERROR", message="wechat_clawbot config_key must be us or hk")
    return text


def _load_bot_behavior_config(*, config_path: str | None) -> dict[str, Any]:
    from src.application.bot.control.config_loader import load_bot_config

    explicit_config_path = bool(config_path is not None and str(config_path).strip())
    try:
        _path, cfg = load_bot_config(config_path=config_path, missing_ok=not explicit_config_path)
    except AgentToolError:
        if explicit_config_path:
            raise
        return {}
    return cfg if cfg else {}


def _config_non_negative_float(explicit: float | None, configured: Any, *, default: float) -> float:
    raw = explicit if explicit is not None else configured
    if raw is None or str(raw).strip() == "":
        raw = default
    try:
        value = float(raw)
    except Exception:
        value = default
    return max(0.0, value)


def _parse_utc_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@contextmanager
def _single_instance_lock(lock_path: str | os.PathLike[str] | None) -> Any:
    with single_instance_lock(
        lock_path,
        busy_message="another WeChat ClawBot inbound client is already running",
    ):
        yield
