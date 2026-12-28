from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, cast

from src.application.bot.control.config_loader import load_bot_config
from src.application.bot.control.audit import InboundAuditStore, default_audit_db_path
from src.application.bot.control.policy import (ReplyAuthorizationError, check_reply_authorization, reply_authorization_predicate, require_inbound_channel)
from src.application.bot.control.settings import DEFAULT_CONTEXT_WINDOW_MESSAGES, BotSettings, BotLlmSettings
from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response, mask_path
from domain.domain.multi_tick import FEISHU_APP_NOTIFICATION_PROVIDER
from src.application.channels.feishu import build_feishu_inbound_channel_service
from src.application.channels.feishu_reply_renderer import (
    is_feishu_reply_envelope,
    legacy_text_envelope,
    render_feishu_conversation_reply,
)
from src.application.channels.service import ChannelService
from src.application.channels.reply_decision import (
    decide_inbound_reply,
    inbound_command_id as _inbound_command_id,
    inbound_error_code as _inbound_error_code,
    inbound_message_data as _inbound_message_data,
    inbound_message_result as _inbound_result,
    permission_denied_message as _permission_denied_message,
    permission_denied_should_stay_silent as _permission_denied_should_stay_silent,
)
from src.application.analysis_routing import (
    ANALYSIS_REPLY_ROUTE,
    DETERMINISTIC_REPLY_ROUTE,
    analysis_control_replacement,
    parse_strict_prompt,
)
from src.application.bot.host_schema import (
    effective_reply_payload_expiry,
    verify_reply_payload_integrity,
)
from src.application.bot.host_store import (
    BotHostStore,
    REPLY_OUTCOME_UNKNOWN,
    ReplyPayloadConflictError,
    purge_existing_expired_replies,
)
from src.application.inbound_audit_paths import resolve_audit_db_path
from src.infrastructure.private_storage import private_path
from src.application.inbound.feishu import (
    feishu_payload_to_inbound_request,
    prepare_feishu_ack_target,
    prepare_feishu_analysis_control,
)
from src.application.secret_resolver import (
    DEFAULT_FEISHU_BOT_APP_ID_ENV,
    resolve_feishu_bot_config,
)
from src.application.secret_store import FEISHU_BOT_APP_SECRET
from src.application.settings import bootstrapped_env_file_keys_for, build_effective_env
from src.infrastructure.feishu_bitable import (
    FeishuAuthError,
    FeishuPermissionError,
    FeishuPermanentError,
    FeishuRateLimitError,
    FeishuTransientError,
)
from src.infrastructure.feishu_bot import (
    FEISHU_REPLY_TOO_LARGE,
    add_message_reaction,
    permanent_failure_allows_fallback,
    reply_message,
)
from src.infrastructure.feishu_ws_client import is_feishu_ws_sdk_available, start_feishu_ws_client
from src.application.payload_helpers import as_dict as _dict
from src.application.payload_helpers import first_text as _first_text
from src.application.channels.reply_decision import public_inbound_summary as _public_inbound_summary
from src.application.payload_helpers import config_bool as _config_bool
from src.application.payload_helpers import config_positive_int as _config_positive_int
from src.application.file_locks import single_instance_lock


DEFAULT_FEISHU_REPLY_MAX_CHARS = 3500
DEFAULT_FEISHU_WS_QUEUE_SIZE = 100
FEISHU_OUTBOX_RETRY_INTERVAL_SECONDS = 1.0

ReplyFn = Callable[..., dict[str, Any]]
ReactionFn = Callable[..., dict[str, Any]]
StartClientFn = Callable[..., None]
SdkAvailableFn = Callable[[], bool]
ExecuteToolFn = Callable[[str, dict[str, Any]], dict[str, Any]]

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeishuWsSettings:
    config_key: str | None = None
    config_path: str | None = None
    bot_config_path: str | None = None
    audit_db: str | None = None
    allowed_senders: str | None = None
    allowed_senders_fn: Callable[[], str | None] | None = field(default=None, repr=False, compare=False)
    app_id: str = ""
    app_secret: str = ""
    reply_enabled: bool = True
    reply_in_thread: bool = False
    max_reply_chars: int = DEFAULT_FEISHU_REPLY_MAX_CHARS
    ack_reaction: str = ""
    queue_size: int = DEFAULT_FEISHU_WS_QUEUE_SIZE
    bot_enabled: bool = False
    bot_context_window_messages: int = DEFAULT_CONTEXT_WINDOW_MESSAGES
    bot_default_market_scope: str = ""
    bot_llm: BotLlmSettings = field(default_factory=BotLlmSettings)
    metadata_only: bool = False

    def current_allowed_senders(self) -> str | None:
        # Explicit constructor injection is fixed; the production builder binds a live source.
        return self.allowed_senders_fn() if self.allowed_senders_fn else self.allowed_senders

    def validate_for_serve(self) -> None:
        if not (self.config_path or self.config_key):
            raise AgentToolError(
                code="CONFIG_ERROR",
                message="missing inbound runtime config scope for Feishu WebSocket",
                hint="Pass --config-key us/hk, --config-path, or set bot.default_market_scope explicitly.",
            )
        if not self.allowed_senders:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message="missing inbound sender allowlist for Feishu WebSocket",
                hint="Set OM_FEISHU_BOT_USER_OPEN_ID or OM_FEISHU_BOT_ALLOWED_OPEN_IDS.",
            )
        if not (self.app_id and self.app_secret):
            if self.metadata_only and self.app_id:
                # Check/diagnostic mode: app_secret may be unresolvable in this
                # subprocess context (e.g. missing CREDENTIALS_DIRECTORY).
                # Report the status without blocking on value resolution.
                return
            raise AgentToolError(
                code="CONFIG_ERROR",
                message="missing Feishu app credentials for long-connection inbound",
                hint=(
                    f"Set {DEFAULT_FEISHU_BOT_APP_ID_ENV} and provision "
                    f"{FEISHU_BOT_APP_SECRET}."
                ),
            )

    def redacted_status(self, *, sdk_available: bool | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "config_key": self.config_key,
            "config_path": self.config_path,
            "bot_config_path": self.bot_config_path,
            "audit_db": mask_path(self.audit_db),
            "allowed_senders_configured": bool(self.allowed_senders),
            "app_id_configured": bool(self.app_id),
            "app_secret_configured": bool(self.app_secret),
            "reply_enabled": bool(self.reply_enabled),
            "reply_in_thread": bool(self.reply_in_thread),
            "max_reply_chars": int(self.max_reply_chars),
            "ack_reaction": self.ack_reaction,
            "queue_size": int(self.queue_size),
            "bot_enabled": bool(self.bot_enabled),
            "bot_context_window_messages": int(self.bot_context_window_messages),
            "bot_default_market_scope": self.bot_default_market_scope,
            "bot_llm": self.bot_llm.public_payload(),
        }
        if sdk_available is not None:
            out["sdk_available"] = bool(sdk_available)
        return out


def build_feishu_ws_settings(
    *,
    config_key: str | None = None,
    config_path: str | None = None,
    bot_config_path: str | None = None,
    audit_db: str | None = None,
    reply_enabled: bool | None = None,
    reply_in_thread: bool | None = None,
    max_reply_chars: int | None = None,
    queue_size: int | None = None,
    environ: Mapping[str, str] | None = None,
    env_file: str | Path | None = None,
    credential_env_file: str | Path | None = None,
    metadata_only: bool = False,
) -> FeishuWsSettings:
    effective_env = build_effective_env(environ=environ, env_file=env_file)
    acl_keys = {"OM_FEISHU_BOT_ALLOWED_OPEN_IDS", "OM_FEISHU_BOT_USER_OPEN_ID"}
    file_owned = {key for key in acl_keys if effective_env.source_of(key) and effective_env.source_of(key).source == "env_file"}
    if effective_env.env_file is not None:
        file_owned.update(
            bootstrapped_env_file_keys_for(
                acl_keys,
                env_file=effective_env.env_file,
                environ=effective_env.values,
            )
        )
    # Systemd can inject ACLs from a root-only EnvironmentFile. Bind the ordinary
    # file for refresh only when this loader (or CLI bootstrap) actually sourced
    # an ACL key from it.
    bound_env_file = effective_env.env_file if file_owned else None
    bound_credential_env_file: Path | None = None
    if credential_env_file is not None and str(credential_env_file).strip():
        effective_env = build_effective_env(
            environ=effective_env.values,
            env_file=credential_env_file,
        )
        bound_credential_env_file = effective_env.env_file
    file_owned.update(key for key in acl_keys if effective_env.source_of(key) and effective_env.source_of(key).source == "env_file")

    def current_allowlist() -> str:
        base = dict(os.environ if environ is None else environ)
        for key in file_owned:
            base.pop(key, None)
        for bound_file in (bound_env_file, bound_credential_env_file):
            if bound_file is None or not str(bound_file).strip():
                continue
            loaded = build_effective_env(environ=base, env_file=bound_file)
            if not loaded.env_file_loaded or loaded.warnings:
                is_temp_io = loaded.env_file_error_kind == "io_error"
                raise ReplyAuthorizationError(
                    "sender authorization source unavailable",
                    revoked=not is_temp_io,
                )
            base = loaded.values
        # Resolve the refreshed values without an implicit second env-file load,
        # which would also overwrite the explicit credential-file overlay.
        base.pop("OM_ENV_FILE", None)
        return resolve_feishu_bot_config(environ=base, metadata_only=True).default_allowed_senders()

    env = effective_env.values
    channel_credentials = resolve_feishu_bot_config(environ=env, metadata_only=metadata_only)
    bot_cfg = _load_bot_behavior_config(config_path=bot_config_path)
    behavior_cfg = _dict(_dict(bot_cfg.get("inbound")).get("feishu_ws"))
    bot_settings = BotSettings.from_runtime_config(bot_cfg)
    default_config_key = (
        bot_settings.default_market_scope
        if bot_settings.default_market_scope in {"us", "hk"}
        else None
    )
    resolved_config_path = _first_text(config_path)
    return FeishuWsSettings(
        config_key=str(config_key or (None if resolved_config_path else default_config_key) or "").strip().lower() or None,
        config_path=resolved_config_path,
        bot_config_path=_first_text(bot_config_path),
        audit_db=_first_text(audit_db, env.get("OM_INBOUND_AUDIT_DB")),
        allowed_senders=channel_credentials.default_allowed_senders(),
        allowed_senders_fn=current_allowlist,
        app_id=channel_credentials.app_id,
        app_secret=channel_credentials.app_secret,
        reply_enabled=_config_bool(reply_enabled, behavior_cfg.get("reply_enabled"), default=True),
        reply_in_thread=_config_bool(reply_in_thread, behavior_cfg.get("reply_in_thread"), default=False),
        max_reply_chars=_config_positive_int(
            max_reply_chars,
            behavior_cfg.get("max_reply_chars"),
            default=DEFAULT_FEISHU_REPLY_MAX_CHARS,
        ),
        ack_reaction=_normalize_ack_reaction(behavior_cfg.get("ack_reaction")),
        queue_size=_config_positive_int(
            queue_size,
            behavior_cfg.get("queue_size"),
            default=DEFAULT_FEISHU_WS_QUEUE_SIZE,
        ),
        bot_enabled=bool(bot_settings.enabled),
        bot_context_window_messages=bot_settings.context_window_messages,
        bot_default_market_scope=bot_settings.default_market_scope,
        bot_llm=bot_settings.llm,
        metadata_only=metadata_only,
    )


def check_feishu_ws_settings(
    settings: FeishuWsSettings,
    *,
    sdk_available_fn: SdkAvailableFn | None = None,
) -> dict[str, Any]:
    config_ok = True
    error: dict[str, Any] | None = None
    try:
        require_inbound_channel("feishu", settings.bot_config_path)
        settings.validate_for_serve()
    except AgentToolError as err:
        config_ok = False
        error = build_error_payload(err)
    sdk_available = bool((sdk_available_fn or is_feishu_ws_sdk_available)())
    if config_ok and not sdk_available:
        error = build_error_payload(
            AgentToolError(
                code="CONFIG_ERROR",
                message="Feishu WebSocket SDK is missing",
                hint="运行 om plugins list 检查安装；用 om plugins install feishu --confirm 安装渠道。已有安装的 SDK 故障按安装指南修复。",
            )
        )
    return build_response(
        tool_name="inbound.feishu_ws.check",
        ok=bool(config_ok and sdk_available),
        data={"settings": settings.redacted_status(sdk_available=sdk_available)},
        error=error,
    )


def handle_feishu_ws_event(
    payload: dict[str, Any],
    *,
    settings: FeishuWsSettings,
    reply_fn: ReplyFn = reply_message,
    reaction_fn: ReactionFn = add_message_reaction,
    channel_service: ChannelService | None = None,
    execute_tool_fn: ExecuteToolFn | None = None,
    analysis_runner: Any | None = None,
    stop_event: threading.Event | None = None,
    retry_outbox: bool = True,
    react_in_handler: bool = True,
    received_monotonic: float | None = None,
) -> dict[str, Any]:
    try:
        require_inbound_channel("feishu", settings.bot_config_path)
    except AgentToolError as exc:
        return build_response(tool_name="inbound.feishu_ws", ok=False, error=build_error_payload(exc))
    event_ref = _event_ref(payload)
    handler_started = time.monotonic()
    received_monotonic = handler_started if received_monotonic is None else received_monotonic
    expired = handler_started >= received_monotonic + 180

    stage_started = time.monotonic()
    if not retry_outbox:
        outbox_retry = {"attempted": False, "reason": "worker_outbox_disabled"}
    elif expired:
        outbox_retry = {"attempted": False, "reason": "budget_exhausted"}
    else:
        outbox_retry = _retry_pending_feishu_reply(settings=settings, reply_fn=reply_fn)
    outbox_retry_ms = _duration_ms(stage_started, time.monotonic())

    inbound_kwargs: dict[str, Any] = {"allowed_senders": settings.current_allowed_senders(),
                                      "received_monotonic": received_monotonic}
    bot_reply_options: dict[str, Any] = {
        "bot_reply_enabled": settings.reply_enabled,
        "reply_in_thread": settings.reply_in_thread,
        "max_reply_chars": settings.max_reply_chars,
        "reply_sender_identity": settings.app_id,
        "config_key": settings.config_key,
        "config_path": settings.config_path,
    }
    raw_header = payload.get("header") if isinstance(payload, dict) and isinstance(payload.get("header"), dict) else {}
    raw_event_type = str(raw_header.get("event_type") or (payload.get("type") if isinstance(payload, dict) else "") or "").strip()
    if raw_event_type == "card.action.trigger" and settings.app_id and settings.app_secret:
        from src.infrastructure.feishu_bot import patch_message as _feishu_patch_message

        def _ws_patch_card(**kwargs: Any) -> dict[str, Any]:
            return _feishu_patch_message(
                app_id=settings.app_id,
                app_secret=settings.app_secret,
                message_id=str(kwargs["message_id"]),
                content=dict(kwargs["content"]),
            )

        bot_reply_options["patch_fn"] = _ws_patch_card
    inbound_kwargs["bot_reply_options"] = bot_reply_options
    if execute_tool_fn is not None:
        inbound_kwargs["execute_tool_fn"] = execute_tool_fn
    if analysis_runner is not None:
        inbound_kwargs["analysis_runner"] = analysis_runner
    if stop_event is not None:
        inbound_kwargs["stop_event"] = stop_event
    service = channel_service or build_feishu_inbound_channel_service()

    stage_started = time.monotonic()
    try:
        require_inbound_channel("feishu", settings.bot_config_path)
    except AgentToolError as exc:
        return build_response(tool_name="inbound.feishu_ws", ok=False, error=build_error_payload(exc))
    inbound = service.handle_inbound(
        FEISHU_APP_NOTIFICATION_PROVIDER,
        payload,
        config_key=settings.config_key,
        config_path=settings.config_path,
        audit_db=settings.audit_db,
        bot_config_path=settings.bot_config_path,
        **inbound_kwargs,
    )
    inbound_ms = _duration_ms(stage_started, time.monotonic())

    reaction_started = time.monotonic()
    reaction_status = _maybe_react(
        inbound=inbound,
        settings=settings,
        reaction_fn=reaction_fn,
        send_reaction=react_in_handler and not expired,
    )
    reaction_ms = _duration_ms(reaction_started, time.monotonic())

    stage_started = time.monotonic()
    reply_status = _maybe_reply(inbound=inbound, settings=settings, reply_fn=reply_fn)
    _record_reply_receipt(inbound=inbound, settings=settings, reply_status=reply_status)
    reply_ms = _duration_ms(stage_started, time.monotonic())
    total_ms = _duration_ms(handler_started, time.monotonic())

    LOG.info(
        "feishu_ws_handler event_ref=%s outbox_retry_ms=%d inbound_ms=%d "
        "reaction_ms=%d reply_ms=%d total_ms=%d",
        event_ref,
        outbox_retry_ms,
        inbound_ms,
        reaction_ms,
        reply_ms,
        total_ms,
    )
    return build_response(
        tool_name="inbound.feishu_ws",
        ok=bool(inbound.get("ok", False)) and bool(reply_status.get("ok", True)),
        data={
            "event": _event_summary(payload),
            "inbound": _public_inbound_summary(inbound),
            "reaction": _status_only(reaction_status),
            "reply": _status_only(reply_status),
            "outbox_retry": _status_only(outbox_retry),
        },
        error=(
            {
                "code": str(_dict(inbound.get("error")).get("code") or "INBOUND_PROCESSING_FAILED"),
                "message": "Feishu inbound processing failed",
            }
            if not bool(inbound.get("ok", False))
            else None
        ),
    )


@dataclass(frozen=True)
class _FeishuBusinessJob:
    payload: dict[str, Any]
    received_monotonic: float
    event_ref: str


@dataclass(frozen=True)
class _FeishuAckJob:
    message_id: str
    emoji_type: str
    received_monotonic: float
    event_ref: str


def _is_feishu_prompt_event(payload: dict[str, Any]) -> bool:
    """Pure in-memory classifier to route slow private /prompt jobs onto the dedicated analysis worker."""
    try:
        req = feishu_payload_to_inbound_request(payload)
    except Exception:
        return False
    if (
        req.chat_kind != "private"
        or req.origin != "direct_text"
        or not isinstance(req.native_text, str)
        or not req.native_text
        or not isinstance(req.native_message_id, str)
        or not req.native_message_id
    ):
        return False
    replacement = analysis_control_replacement(req.native_text)
    candidate = replacement if replacement is not None else req.native_text
    if not candidate:
        return False
    return parse_strict_prompt(candidate).kind == "prompt_question"


def serve_feishu_ws(
    settings: FeishuWsSettings,
    *,
    reply_fn: ReplyFn = reply_message,
    reaction_fn: ReactionFn = add_message_reaction,
    execute_tool_fn: ExecuteToolFn | None = None,
    analysis_runner: Any | None = None,
    start_client_fn: StartClientFn = start_feishu_ws_client,
    lock_path: str | os.PathLike[str] | None = None,
) -> None:
    _purge_existing_feishu_expired_replies(settings.audit_db)
    require_inbound_channel("feishu", settings.bot_config_path)
    settings.validate_for_serve()
    with _single_instance_lock(lock_path):
        business_worker = _FeishuWsWorker(
            settings=settings,
            reply_fn=reply_fn,
            reaction_fn=reaction_fn,
            execute_tool_fn=execute_tool_fn,
            analysis_runner=analysis_runner,
            worker_name="om-feishu-ws-worker",
            poll_outbox=True,
        )
        analysis_worker = _FeishuWsWorker(
            settings=settings,
            reply_fn=reply_fn,
            reaction_fn=reaction_fn,
            execute_tool_fn=execute_tool_fn,
            analysis_runner=analysis_runner,
            worker_name="om-feishu-ws-analysis-worker",
            poll_outbox=False,
            stop_join_timeout=15.0,
        )
        emoji_type = _normalize_ack_reaction(settings.ack_reaction)
        ack_worker = (
            _FeishuAckWorker(settings=settings, reaction_fn=reaction_fn)
            if emoji_type
            else None
        )
        coordinator_lock = threading.Lock()
        coordinator_accepting = True

        business_worker.start()
        analysis_worker.start()
        if ack_worker is not None:
            ack_worker.start()

        def _on_event(payload: dict[str, Any]) -> None:
            nonlocal coordinator_accepting
            received_monotonic = time.monotonic()
            with coordinator_lock:
                if not coordinator_accepting:
                    return
                try:
                    require_inbound_channel("feishu", settings.bot_config_path)
                except AgentToolError as exc:
                    LOG.warning("Feishu event blocked: %s", exc.code)
                    return
                event_ref = _event_ref(payload)
                preflight_started = time.monotonic()
                ack_target: dict[str, Any] | None = None
                ack_reason = "disabled"
                if ack_worker is not None:
                    try:
                        ack_target = prepare_feishu_ack_target(
                            payload,
                            allowed_senders=settings.current_allowed_senders(),
                            bot_config_path=settings.bot_config_path,
                        )
                        ack_reason = (
                            "ready"
                            if bool(ack_target.get("ready"))
                            else str(ack_target.get("reason") or "not_ready")
                        )
                    except Exception as exc:
                        ack_reason = "preflight_failed"
                        LOG.warning(
                            "failed to prepare Feishu ACK target event_ref=%s error_type=%s",
                            event_ref,
                            type(exc).__name__,
                        )
                preflight_ms = _duration_ms(preflight_started, time.monotonic())

                analysis_control_failed = False
                try:
                    prepare_feishu_analysis_control(payload,
                        allowed_senders=settings.current_allowed_senders(), config_key=settings.config_key,
                        config_path=settings.config_path, audit_db=settings.audit_db,
                        bot_config_path=settings.bot_config_path,
                        received_monotonic=received_monotonic)
                except Exception as exc:
                    analysis_control_failed = True
                    LOG.warning("Feishu analysis control unavailable event_ref=%s error_type=%s",
                        event_ref, type(exc).__name__)
                # Route slow /prompt tasks to the dedicated analysis worker so deterministic
                # commands (/status, /positions, /help, cancel) are never blocked.
                target_worker = analysis_worker if _is_feishu_prompt_event(payload) else business_worker
                business_status = (
                    "control_unavailable"
                    if analysis_control_failed
                    else target_worker.submit(payload, received_monotonic=received_monotonic)
                )
                ack_status = "disabled" if ack_worker is None else "not_ready"
                if (
                    business_status == "accepted"
                    and ack_worker is not None
                    and ack_target is not None
                    and bool(ack_target.get("ready"))
                ):
                    ack_status = ack_worker.submit(
                        message_id=str(ack_target.get("message_id") or ""),
                        emoji_type=emoji_type,
                        received_monotonic=received_monotonic,
                        event_ref=event_ref,
                    )
                elif business_status != "accepted" and ack_worker is not None:
                    ack_status = "not_submitted"

                dispatch_log_fn = (
                    LOG.warning
                    if business_status == "queue_full"
                    or ack_status == "queue_full"
                    or ack_reason == "preflight_failed"
                    else LOG.info
                )
                dispatch_log_fn(
                    "feishu_ws_dispatch event_ref=%s business=%s ack=%s ack_reason=%s "
                    "preflight_ms=%d callback_ms=%d",
                    event_ref,
                    business_status,
                    ack_status,
                    ack_reason,
                    preflight_ms,
                    _duration_ms(received_monotonic, time.monotonic()),
                )

        try:
            require_inbound_channel("feishu", settings.bot_config_path)
            start_client_fn(
                app_id=settings.app_id,
                app_secret=settings.app_secret,
                on_event=_on_event,
            )
        finally:
            with coordinator_lock:
                coordinator_accepting = False
            if ack_worker is not None:
                ack_worker.stop()
            analysis_worker.stop()
            business_worker.stop()


class _FeishuWsWorker:
    def __init__(
        self,
        *,
        settings: FeishuWsSettings,
        reply_fn: ReplyFn,
        reaction_fn: ReactionFn,
        execute_tool_fn: ExecuteToolFn | None,
        analysis_runner: Any | None = None,
        worker_name: str = "om-feishu-ws-worker",
        poll_outbox: bool = True,
        stop_join_timeout: float = 5.0,
    ) -> None:
        self._settings = settings
        self._reply_fn = reply_fn
        self._reaction_fn = reaction_fn
        self._execute_tool_fn = execute_tool_fn
        self._analysis_runner = analysis_runner
        self._worker_name = worker_name
        self._poll_outbox = bool(poll_outbox)
        self._stop_join_timeout = float(stop_join_timeout)
        self._queue: queue.Queue[_FeishuBusinessJob | None] = queue.Queue(
            maxsize=max(1, int(settings.queue_size))
        )
        self._lifecycle_lock = threading.Lock()
        self._accepting = True
        self._stop_requested = threading.Event()
        self._thread = threading.Thread(target=self._run, name=worker_name, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with self._lifecycle_lock:
            if not self._accepting:
                return
            self._accepting = False
            self._stop_requested.set()
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
        self._thread.join(timeout=self._stop_join_timeout)
        if self._thread.is_alive():
            LOG.warning(
                "Feishu worker %s did not stop within %.1f seconds",
                self._worker_name,
                self._stop_join_timeout,
            )

    def submit(
        self,
        payload: dict[str, Any],
        *,
        received_monotonic: float | None = None,
    ) -> str:
        received = time.monotonic() if received_monotonic is None else float(received_monotonic)
        job = _FeishuBusinessJob(
            payload=dict(payload),
            received_monotonic=received,
            event_ref=_event_ref(payload),
        )
        with self._lifecycle_lock:
            if not self._accepting:
                return "stopped"
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                return "queue_full"
        return "accepted"

    def _run(self) -> None:
        next_outbox_retry = 0.0
        while not self._stop_requested.is_set():
            if self._poll_outbox and time.monotonic() >= next_outbox_retry:
                try:
                    _retry_pending_feishu_reply(
                        settings=self._settings,
                        reply_fn=self._reply_fn,
                        stop_requested=self._stop_requested,
                        _background_poll=True,
                    )
                except Exception as exc:
                    LOG.warning("failed to recover Feishu reply error_type=%s", type(exc).__name__)
                finally:
                    next_outbox_retry = time.monotonic() + FEISHU_OUTBOX_RETRY_INTERVAL_SECONDS
            try:
                job = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._stop_requested.is_set():
                    return
                continue
            if job is None or self._stop_requested.is_set():
                job = None
                return
            process_started = time.monotonic()
            status = "ok"
            event_ref = job.event_ref
            received_monotonic = job.received_monotonic
            result: dict[str, Any] | None = None
            try:
                result = handle_feishu_ws_event(
                    job.payload,
                    settings=self._settings,
                    reply_fn=self._reply_fn,
                    reaction_fn=self._reaction_fn,
                    execute_tool_fn=self._execute_tool_fn,
                    analysis_runner=self._analysis_runner,
                    stop_event=self._stop_requested,
                    retry_outbox=self._poll_outbox,
                    react_in_handler=False,
                    received_monotonic=received_monotonic,
                )
                if not bool(result.get("ok", False)):
                    status = "failed"
            except Exception as exc:
                status = "failed"
                LOG.warning(
                    "failed to process Feishu WebSocket event event_ref=%s error_type=%s",
                    event_ref,
                    type(exc).__name__,
                )
            finally:
                # Release payload and response references immediately so idle workers
                # never retain sensitive inbound text when no further traffic arrives.
                job = None
                result = None
            finished = time.monotonic()
            LOG.info(
                "feishu_ws_event event_ref=%s status=%s queue_wait_ms=%d process_ms=%d total_ms=%d",
                event_ref,
                status,
                _duration_ms(received_monotonic, process_started),
                _duration_ms(process_started, finished),
                _duration_ms(received_monotonic, finished),
            )


class _FeishuAckWorker:
    def __init__(
        self,
        *,
        settings: FeishuWsSettings,
        reaction_fn: ReactionFn,
    ) -> None:
        self._settings = settings
        self._reaction_fn = reaction_fn
        self._queue: queue.Queue[_FeishuAckJob | None] = queue.Queue(
            maxsize=min(4, max(1, int(settings.queue_size)))
        )
        self._lifecycle_lock = threading.Lock()
        self._accepting = True
        self._stop_requested = threading.Event()
        self._thread = threading.Thread(target=self._run, name="om-feishu-ack-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def submit(
        self,
        *,
        message_id: str,
        emoji_type: str,
        received_monotonic: float,
        event_ref: str,
    ) -> str:
        job = _FeishuAckJob(
            message_id=str(message_id),
            emoji_type=str(emoji_type),
            received_monotonic=float(received_monotonic),
            event_ref=str(event_ref),
        )
        with self._lifecycle_lock:
            if not self._accepting:
                return "stopped"
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                return "queue_full"
        return "accepted"

    def stop(self) -> None:
        dropped: list[_FeishuAckJob] = []
        with self._lifecycle_lock:
            if not self._accepting:
                return
            self._accepting = False
            self._stop_requested.set()
            while True:
                try:
                    queued = self._queue.get_nowait()
                except queue.Empty:
                    break
                if queued is not None:
                    dropped.append(queued)
            self._queue.put_nowait(None)

        stopped_at = time.monotonic()
        for job in dropped:
            LOG.warning(
                "feishu_ws_ack event_ref=%s status=shutdown_dropped queue_wait_ms=%d "
                "reaction_ms=0 total_ms=%d",
                job.event_ref,
                _duration_ms(job.received_monotonic, stopped_at),
                _duration_ms(job.received_monotonic, stopped_at),
            )
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            LOG.warning("Feishu ACK worker did not stop within 5 seconds status=inflight_unfinished")

    def _run(self) -> None:
        while True:
            try:
                job = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._stop_requested.is_set():
                    return
                continue
            if job is None:
                return

            reaction_started = time.monotonic()
            event_ref = job.event_ref
            received_monotonic = job.received_monotonic
            queue_wait_ms = _duration_ms(received_monotonic, reaction_started)
            if reaction_started - received_monotonic > 3.0:
                job = None
                LOG.warning(
                    "feishu_ws_ack event_ref=%s status=stale_dropped queue_wait_ms=%d "
                    "reaction_ms=0 total_ms=%d",
                    event_ref,
                    queue_wait_ms,
                    queue_wait_ms,
                )
                continue

            status = "sent"
            error_type = ""
            try:
                require_inbound_channel("feishu", self._settings.bot_config_path)
                self._reaction_fn(
                    app_id=self._settings.app_id,
                    app_secret=self._settings.app_secret,
                    message_id=job.message_id,
                    emoji_type=job.emoji_type,
                    before_send=lambda: require_inbound_channel("feishu", self._settings.bot_config_path),
                )
            except Exception as exc:
                status = "failed"
                error_type = type(exc).__name__
            finally:
                job = None
            finished = time.monotonic()
            log_fn = LOG.info if status == "sent" else LOG.warning
            log_fn(
                "feishu_ws_ack event_ref=%s status=%s queue_wait_ms=%d reaction_ms=%d "
                "total_ms=%d error_type=%s",
                event_ref,
                status,
                queue_wait_ms,
                _duration_ms(reaction_started, finished),
                _duration_ms(received_monotonic, finished),
                error_type or "none",
            )


def _maybe_react(
    *,
    inbound: dict[str, Any],
    settings: FeishuWsSettings,
    reaction_fn: ReactionFn,
    send_reaction: bool = True,
) -> dict[str, Any]:
    try:
        require_inbound_channel("feishu", settings.bot_config_path)
    except AgentToolError as exc:
        return {"attempted": False, "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
    data = _inbound_message_data(inbound)
    if data is None:
        return {"attempted": False, "ok": True, "reason": "not_message"}

    inbound_result = _inbound_result(data)
    if _inbound_error_code(inbound_result) == "PERMISSION_DENIED":
        if _permission_denied_should_stay_silent(inbound_result):
            return {"attempted": False, "ok": True, "reason": "permission_denied"}

    emoji_type = _normalize_ack_reaction(settings.ack_reaction)
    if not emoji_type:
        return {"attempted": False, "ok": True, "reason": "reaction_disabled"}
    if not (settings.app_id and settings.app_secret):
        return {"attempted": True, "ok": False, "reason": "missing_app_credentials"}

    message_id = _message_id_from_inbound_data(data)
    if not message_id:
        return {"attempted": True, "ok": False, "reason": "missing_message_id"}
    if not send_reaction:
        return {"attempted": False, "ok": True, "reason": "transport_managed"}

    try:
        api_response = reaction_fn(
            app_id=settings.app_id,
            app_secret=settings.app_secret,
            message_id=message_id,
            emoji_type=emoji_type,
            before_send=lambda: require_inbound_channel("feishu", settings.bot_config_path),
        )
    except AgentToolError as exc:
        return {"attempted": False, "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
    except Exception as exc:
        return {
            "attempted": True,
            "ok": False,
            "reason": "reaction_failed",
            "message_ref": _opaque_reference("message", message_id),
            "emoji_type": emoji_type,
            "error_code": type(exc).__name__,
        }
    return {
        "attempted": True,
        "ok": True,
        "reason": "sent",
        "message_ref": _opaque_reference("message", message_id),
        "emoji_type": emoji_type,
        "provider_response_code": _reply_api_code(api_response),
    }


def _maybe_reply(
    *,
    inbound: dict[str, Any],
    settings: FeishuWsSettings,
    reply_fn: ReplyFn,
) -> dict[str, Any]:
    try:
        require_inbound_channel("feishu", settings.bot_config_path)
    except AgentToolError as exc:
        return {"attempted": False, "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
    decision = decide_inbound_reply(
        inbound,
        reply_enabled=settings.reply_enabled,
        max_reply_chars=0,
        permission_denied_message_fn=_permission_denied_message,
    )
    if not decision.should_send:
        return decision.status
    if not (settings.app_id and settings.app_secret):
        return {"attempted": True, "ok": False, "reason": "missing_app_credentials"}

    message_id = _message_id_from_inbound_data(decision.data)
    if not message_id:
        return {"attempted": True, "ok": False, "reason": "missing_message_id"}
    command_id = _inbound_command_id(decision.inbound_result)
    envelope = render_feishu_conversation_reply(
        message_id=message_id,
        text=decision.text,
        reply_in_thread=settings.reply_in_thread,
        max_chars=settings.max_reply_chars,
        render_route=_inbound_render_route(decision.inbound_result),
    )
    outbox: BotHostStore | None = None
    delivery_key: str | None = None
    claimed: dict[str, Any] | None = None
    reply_route = _inbound_reply_route(decision.inbound_result)
    if command_id:
        outbox = BotHostStore(InboundAuditStore(settings.audit_db).path)
        delivery_key = f"feishu:{command_id}"
        try:
            record = outbox.enqueue_reply(
                delivery_key=delivery_key,
                channel="feishu",
                payload=envelope,
                authorization=InboundAuditStore(settings.audit_db).replay_authorization(command_id),
                reply_route=reply_route,
            )
        except ReplyPayloadConflictError:
            return {
                "attempted": False,
                "ok": False,
                "reason": "reply_payload_conflict",
                "error_code": "REPLY_PAYLOAD_CONFLICT",
                "delivery_key": delivery_key,
            }
        if str(record.get("status") or "") == "delivered":
            return {
                "attempted": False,
                "ok": True,
                "reason": "idempotent_replay",
                "delivery_key": delivery_key,
            }
        authorize = _feishu_reply_authorizer(settings, allow_unscoped=bool(record.get("enqueued_new")))
        claimed = outbox.claim_reply(delivery_key=delivery_key, authorize=reply_authorization_predicate(authorize))
        if claimed is not None and claimed.get("authorization_blocked"):
            return {"attempted": False, "ok": False, "reason": "authorization_blocked", "delivery_key": delivery_key}
        if claimed is None:
            status = str(record.get("status") or "")
            return {
                "attempted": False,
                "ok": status not in {"terminal_failed", "delivery_unknown"},
                "reason": ("reply_delivery_unknown" if status == "delivery_unknown" else
                           "reply_pending" if status != "terminal_failed" else "reply_terminal_failed"),
                "delivery_key": delivery_key,
            }
        try:
            envelope = _reply_envelope_from_outbox_record(claimed)
        except Exception as exc:
            outbox.mark_reply_failed(
                delivery_key,
                error=f"{type(exc).__name__}: {exc}",
                retryable=False,
                attempt_count=claimed["attempt_count"],
            )
            return {
                "attempted": True,
                "ok": False,
                "reason": "reply_payload_invalid",
                "delivery_key": delivery_key,
                "error_code": type(exc).__name__,
            }
    try:
        is_analysis = reply_route == ANALYSIS_REPLY_ROUTE or (
            claimed is not None and claimed.get("reply_route") == ANALYSIS_REPLY_ROUTE
        )
        delivery = _deliver_feishu_reply(
            settings=settings,
            reply_fn=reply_fn,
            envelope=envelope,
            uuid=delivery_key or command_id,
            before_send=_reply_send_guard(claimed, store=outbox, authorize=authorize) if claimed is not None else None,
            authorize_channel_in_guard=claimed is not None,
            allow_fallback=(not is_analysis) and (claimed is None or claimed.get("last_error") != REPLY_OUTCOME_UNKNOWN),
            select_fallback=(lambda: outbox.select_reply_fallback(delivery_key, attempt_count=claimed["attempt_count"]))
                            if (outbox is not None and not is_analysis) else None,
        )
        api_response = delivery["api_response"]
    except ReplyAuthorizationError as blocked:
        if outbox is not None and delivery_key:
            revoke_now = is_analysis and blocked.revoked
            outbox.mark_reply_failed(
                delivery_key,
                error="authorization_revoked" if revoke_now else "authorization_blocked",
                retryable=not revoke_now,
                attempt_count=claimed["attempt_count"],
            )
        return {"attempted": blocked.provider_attempted, "ok": False, "reason": "authorization_blocked", "delivery_key": delivery_key,
                **({"error_code": blocked.error_code} if blocked.error_code else {})}
    except _FeishuReplySendBlockedError as blocked:
        if outbox is not None and delivery_key:
            outbox.mark_reply_failed(
                delivery_key,
                error=blocked.reason,
                retryable=False,
                attempt_count=claimed["attempt_count"],
                delivery_unknown=False,
            )
        return {
            "attempted": blocked.provider_attempted,
            "ok": False,
            "reason": blocked.reason,
            **({"delivery_key": delivery_key} if delivery_key else {}),
            **({"error_code": blocked.error_code} if blocked.error_code else {}),
        }
    except _FeishuReplySendDeferredError as deferred:
        if outbox is not None and delivery_key:
            outbox.mark_reply_failed(
                delivery_key,
                error=deferred.reason,
                retryable=True,
                retry_after_seconds=0,
                attempt_count=claimed["attempt_count"],
                delivery_unknown=False,
            )
        return {
            "attempted": deferred.provider_attempted,
            "ok": False,
            "reason": deferred.reason,
            "delivery_key": delivery_key,
            **({"error_code": deferred.error_code} if deferred.error_code else {}),
        }
    except Exception as exc:
        if outbox is not None and delivery_key:
            unknown_outcome = _reply_exception_outcome_unknown(exc)
            outbox.mark_reply_failed(
                delivery_key,
                error=f"{type(exc).__name__}: {exc}",
                retryable=False if is_analysis else _reply_exception_is_retryable(exc),
                attempt_count=claimed["attempt_count"],
                delivery_unknown=unknown_outcome,
            )
        return {
            "attempted": True,
            "ok": False,
            "reason": "reply_failed",
            "error_code": type(exc).__name__,
            "render": _reply_render_status(
                envelope,
                uuid=delivery_key or command_id,
                fallback_used=False,
            ),
            **({"delivery_key": delivery_key} if delivery_key else {}),
        }
    if not _reply_api_success(api_response):
        if outbox is not None and delivery_key:
            unknown_outcome = _reply_response_outcome_unknown(api_response)
            outbox.mark_reply_failed(
                delivery_key,
                error="channel returned an unsuccessful response",
                retryable=False if is_analysis else True,
                attempt_count=claimed["attempt_count"],
                delivery_unknown=unknown_outcome,
            )
        return {
            "attempted": True,
            "ok": False,
            "reason": "reply_failed",
            "provider_response_code": _reply_api_code(api_response),
            "render": _reply_render_status(
                envelope,
                uuid=delivery_key or command_id,
                fallback_used=bool(delivery.get("fallback_used")),
            ),
            **({"delivery_key": delivery_key} if delivery_key else {}),
        }
    outbound_message_id = _reply_api_message_id(api_response)
    reply_status = {
        "attempted": True,
        "ok": True,
        "reason": decision.send_reason,
        "message_ref": _opaque_reference("message", message_id),
        "outbound_message_id": outbound_message_id,
        "provider_response_code": _reply_api_code(api_response),
        "render": _reply_render_status(
            envelope,
            uuid=delivery_key or command_id,
            fallback_used=bool(delivery.get("fallback_used")),
        ),
        **({"delivery_key": delivery_key} if delivery_key else {}),
    }
    if outbox is not None and delivery_key:
        if not outbox.mark_reply_delivered(
            delivery_key, attempt_count=claimed["attempt_count"],
            receipt=_reply_receipt_payload(data=decision.data, reply_status=reply_status),
        ):
            return {"attempted": True, "ok": False, "reason": "claim_superseded", "delivery_key": delivery_key}
    return reply_status


def purge_existing_feishu_expired_replies(
    audit_db: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    env_file: str | Path | None = None,
) -> int:
    explicit = _first_text(audit_db)
    if explicit:
        target = private_path(explicit)
    else:
        env_values = build_effective_env(environ=environ, env_file=env_file).values
        target = resolve_audit_db_path(env_values.get("OM_INBOUND_AUDIT_DB"), environ=env_values)
    return purge_existing_expired_replies(target)


def _purge_existing_feishu_expired_replies(audit_db: str | None) -> None:
    target = private_path(audit_db) if audit_db else default_audit_db_path()
    purge_existing_expired_replies(target)


def _retry_pending_feishu_reply(
    *, settings: FeishuWsSettings, reply_fn: ReplyFn, stop_requested: threading.Event | None = None,
    _background_poll: bool = False,
) -> dict[str, Any]:
    # Decouple expired/terminal payload scrubbing from send switches and channel checks.
    _purge_existing_feishu_expired_replies(settings.audit_db)
    store = None
    if (_background_poll and settings.reply_enabled and settings.app_id and settings.app_secret
            and (stop_requested is None or not stop_requested.is_set())):
        store = BotHostStore(InboundAuditStore(settings.audit_db).path)
        # A timer poll with an empty outbox has no work requiring transport authorization.
        if not store.has_reply_recovery_work():
            return {"attempted": False, "reason": "outbox_empty"}
    try:
        require_inbound_channel("feishu", settings.bot_config_path)
    except AgentToolError as exc:
        return {"attempted": False, "ok": False, "reason": exc.code.lower(), "error_code": exc.code}
    if not settings.reply_enabled:
        return {"attempted": False, "reason": "reply_disabled"}
    if not (settings.app_id and settings.app_secret):
        return {"attempted": False, "reason": "missing_app_credentials"}
    if stop_requested is not None and stop_requested.is_set():
        return {"attempted": False, "reason": "stopped"}
    if store is None:
        store = BotHostStore(InboundAuditStore(settings.audit_db).path)
    authorize = _feishu_reply_authorizer(settings)
    record = store.claim_reply(channel="feishu", authorize=reply_authorization_predicate(authorize))
    if record is None:
        return {"attempted": False, "reason": "outbox_empty"}
    delivery_key = str(record.get("delivery_key") or "")
    if record.get("authorization_blocked"):
        return {"attempted": False, "ok": False, "reason": "authorization_blocked", "delivery_key": delivery_key}
    is_analysis = record.get("reply_route") == ANALYSIS_REPLY_ROUTE
    try:
        envelope = _reply_envelope_from_outbox_record(record)
        if stop_requested is not None and stop_requested.is_set():
            store.mark_reply_failed(delivery_key, error="worker stopped before send", retryable=True,
                                    attempt_count=record["attempt_count"])
            return {"attempted": False, "reason": "stopped", "delivery_key": delivery_key}
        delivery = _deliver_feishu_reply(
            settings=settings,
            reply_fn=reply_fn,
            envelope=envelope,
            uuid=delivery_key,
            before_send=_reply_send_guard(record, store=store, authorize=authorize),
            authorize_channel_in_guard=True,
            allow_fallback=(not is_analysis) and record.get("last_error") != REPLY_OUTCOME_UNKNOWN,
            select_fallback=(
                (lambda: store.select_reply_fallback(delivery_key, attempt_count=record["attempt_count"]))
                if not is_analysis
                else None
            ),
        )
        api_response = delivery["api_response"]
    except ReplyAuthorizationError as blocked:
        revoke_now = is_analysis and blocked.revoked
        store.mark_reply_failed(
            delivery_key,
            error="authorization_revoked" if revoke_now else "authorization_blocked",
            retryable=not revoke_now,
            attempt_count=record["attempt_count"],
        )
        return {"attempted": blocked.provider_attempted, "ok": False, "reason": "authorization_blocked", "delivery_key": delivery_key,
                **({"error_code": blocked.error_code} if blocked.error_code else {})}
    except _FeishuReplySendBlockedError as blocked:
        store.mark_reply_failed(
            delivery_key,
            error=blocked.reason,
            retryable=False,
            attempt_count=record["attempt_count"],
            delivery_unknown=False,
        )
        return {
            "attempted": blocked.provider_attempted,
            "ok": False,
            "reason": blocked.reason,
            "delivery_key": delivery_key,
            **({"error_code": blocked.error_code} if blocked.error_code else {}),
        }
    except _FeishuReplySendDeferredError as deferred:
        store.mark_reply_failed(
            delivery_key,
            error=deferred.reason,
            retryable=True,
            retry_after_seconds=0,
            attempt_count=record["attempt_count"],
            delivery_unknown=False,
        )
        return {
            "attempted": deferred.provider_attempted,
            "ok": False,
            "reason": deferred.reason,
            "delivery_key": delivery_key,
            **({"error_code": deferred.error_code} if deferred.error_code else {}),
        }
    except Exception as exc:
        unknown_outcome = _reply_exception_outcome_unknown(exc)
        store.mark_reply_failed(
            delivery_key,
            error=f"{type(exc).__name__}: {exc}",
            retryable=False if is_analysis else _reply_exception_is_retryable(exc),
            attempt_count=record["attempt_count"],
            delivery_unknown=unknown_outcome,
        )
        return {"attempted": True, "ok": False, "reason": "reply_failed", "delivery_key": delivery_key}
    if not _reply_api_success(api_response):
        unknown_outcome = _reply_response_outcome_unknown(api_response)
        store.mark_reply_failed(
            delivery_key,
            error="channel returned an unsuccessful response",
            retryable=False if is_analysis else True,
            attempt_count=record["attempt_count"],
            delivery_unknown=unknown_outcome,
        )
        return {"attempted": True, "ok": False, "reason": "reply_failed", "delivery_key": delivery_key}
    reply_status = {
        "attempted": True,
        "ok": True,
        "reason": "sent",
        "delivery_key": delivery_key,
        "outbound_message_id": _reply_api_message_id(api_response),
        "provider_response_code": _reply_api_code(api_response),
        "render": _reply_render_status(
            envelope,
            uuid=delivery_key,
            fallback_used=bool(delivery.get("fallback_used")),
        ),
    }
    if not store.mark_reply_delivered(
        delivery_key, attempt_count=record["attempt_count"],
        receipt=_reply_receipt_payload(data={}, reply_status=reply_status),
    ):
        return {"attempted": True, "ok": False, "reason": "claim_superseded", "delivery_key": delivery_key}
    return reply_status


def _reply_envelope_from_outbox_record(record: dict[str, Any]) -> dict[str, Any]:
    payload = verify_reply_payload_integrity(record.get("payload_json"), record.get("payload_sha256"))
    if payload is None:
        raise ValueError("Feishu reply outbox payload integrity verification failed")
    if is_feishu_reply_envelope(payload):
        return payload
    if "text" in payload:
        return legacy_text_envelope(payload)
    raise ValueError(
        "unsupported Feishu reply outbox payload schema: "
        f"{str(payload.get('schema_version') or '<missing>')}"
    )


def _deliver_feishu_reply(
    *,
    settings: FeishuWsSettings,
    reply_fn: ReplyFn,
    envelope: dict[str, Any],
    uuid: str | None,
    before_send: Callable[[], None] | None = None,
    authorize_channel_in_guard: bool = False,
    allow_fallback: bool = True,
    select_fallback: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    selected = bool(envelope.get("fallback_selected"))
    transport = _dict(envelope.get("fallback") if selected else envelope.get("transport"))
    try:
        api_response = _call_feishu_reply_transport(
            settings=settings,
            reply_fn=reply_fn,
            envelope=envelope,
            transport=transport,
            uuid=f"{uuid}:fallback" if selected and uuid else uuid,
            before_send=before_send,
            authorize_channel_in_guard=authorize_channel_in_guard,
        )
        return {"api_response": api_response, "fallback_used": selected}
    except _FeishuReplySendBlockedError:
        raise
    except FeishuPermanentError as exc:
        fallback = _dict(envelope.get("fallback"))
        if (
            selected or not allow_fallback
            or str(envelope.get("render_mode") or "") != "card_markdown_v2"
            or not fallback
            or not _card_permanent_failure_allows_fallback(exc)
        ):
            raise
        primary_attempted = (
            str((exc.response if isinstance(exc.response, dict) else {}).get("local_error_code") or "")
            != FEISHU_REPLY_TOO_LARGE
        )
        if select_fallback is not None and not select_fallback():
            raise FeishuTransientError("reply claim superseded before fallback")
        try:
            api_response = _call_feishu_reply_transport(
                settings=settings,
                reply_fn=reply_fn,
                envelope=envelope,
                transport=fallback,
                uuid=f"{uuid}:fallback" if uuid else None,
                before_send=before_send,
                authorize_channel_in_guard=authorize_channel_in_guard,
            )
        except ReplyAuthorizationError as blocked:
            raise ReplyAuthorizationError(
                str(blocked),
                provider_attempted=primary_attempted or blocked.provider_attempted,
                error_code=blocked.error_code,
                revoked=blocked.revoked,
            ) from blocked
        except _FeishuReplySendDeferredError as deferred:
            raise _FeishuReplySendDeferredError(
                str(deferred),
                reason=deferred.reason,
                provider_attempted=primary_attempted or deferred.provider_attempted,
                error_code=deferred.error_code,
            ) from deferred
        except _FeishuReplySendBlockedError as blocked:
            raise _FeishuReplySendBlockedError(
                str(blocked),
                reason=blocked.reason,
                provider_attempted=primary_attempted or blocked.provider_attempted,
                error_code=blocked.error_code,
            ) from blocked
        return {"api_response": api_response, "fallback_used": True}


def _call_feishu_reply_transport(
    *,
    settings: FeishuWsSettings,
    reply_fn: ReplyFn,
    envelope: dict[str, Any],
    transport: dict[str, Any],
    uuid: str | None,
    before_send: Callable[[], None] | None = None,
    authorize_channel_in_guard: bool = False,
) -> dict[str, Any]:
    message_id = str(envelope.get("message_id") or "").strip()
    msg_type = str(transport.get("msg_type") or "").strip()
    content = _dict(transport.get("content"))
    if not message_id:
        raise ValueError("Feishu reply envelope message_id is required")
    if not msg_type or not content:
        raise ValueError("Feishu reply envelope transport is invalid")
    common = {
        "app_id": settings.app_id,
        "app_secret": settings.app_secret,
        "message_id": message_id,
        "uuid": uuid,
        "reply_in_thread": bool(envelope.get("reply_in_thread")),
    }
    def authorize_send() -> None:
        if not authorize_channel_in_guard or before_send is None:
            try:
                require_inbound_channel("feishu", settings.bot_config_path)
            except AgentToolError as exc:
                raise ReplyAuthorizationError("reply channel unavailable", error_code=exc.code, revoked=False) from exc
        if before_send is not None:
            before_send()

    authorize_send()
    common["before_send"] = authorize_send
    if msg_type == "text":
        text = str(content.get("text") or "")
        if not text.strip():
            raise ValueError("Feishu text reply content is empty")
        return reply_fn(**common, text=text)
    return reply_fn(**common, msg_type=msg_type, content=content)


def _feishu_reply_authorizer(settings: FeishuWsSettings, *, allow_unscoped: bool = False):
    def check(record: dict[str, Any]) -> None:
        check_reply_authorization(record, channel="feishu", current_allowed_senders=settings.current_allowed_senders,
            config_key=settings.config_key, config_path=settings.config_path,
            bot_config_path=settings.bot_config_path, transport_identity=settings.app_id, allow_unscoped=allow_unscoped)
    return check


def _parse_optional_utc(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


class _FeishuReplySendDeferredError(RuntimeError):
    """Local pre-send claim readiness check failed transiently before provider transport."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "reply_claim_check_unavailable",
        provider_attempted: bool = False,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.provider_attempted = provider_attempted
        self.error_code = error_code


class _FeishuReplySendBlockedError(FeishuPermanentError):
    """Local pre-send expiry or claim-readiness block before provider transport."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        provider_attempted: bool = False,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message, response={"local_error_code": reason})
        self.reason = reason
        self.provider_attempted = provider_attempted
        self.error_code = error_code


def _reply_send_guard(
    record: dict[str, Any],
    *,
    store: BotHostStore | None = None,
    authorize: Callable[[dict[str, Any]], None] | None = None,
) -> Callable[[], None]:
    replay_expires = _parse_optional_utc(record.get("replay_until"))
    payload_expires = effective_reply_payload_expiry(
        created_at=record.get("created_at"),
        payload_expires_at=record.get("payload_expires_at"),
        status=str(record.get("status") or ""),
        reply_route=str(record.get("reply_route") or DETERMINISTIC_REPLY_ROUTE),
    )
    deadlines = [dt for dt in (replay_expires, payload_expires) if dt is not None]
    effective_expires = min(deadlines) if deadlines else None
    deadline = (
        time.monotonic() + (effective_expires - datetime.now(timezone.utc)).total_seconds()
        if effective_expires is not None
        else None
    )
    delivery_key = str(record.get("delivery_key") or "").strip()
    claimed_attempt = record.get("attempt_count")

    def _check_local_deadline() -> None:
        now_utc = datetime.now(timezone.utc)
        if effective_expires is not None and (
            now_utc >= effective_expires or (deadline is not None and time.monotonic() >= deadline)
        ):
            if payload_expires is not None and (
                now_utc >= payload_expires
                or (replay_expires is None or payload_expires <= replay_expires)
            ):
                raise _FeishuReplySendBlockedError(
                    "reply payload expired",
                    reason="reply_payload_expired",
                )
            raise _FeishuReplySendBlockedError(
                "reply replay window expired",
                reason="reply_replay_window_expired",
            )

    def _verify_deadline_and_claim() -> None:
        _check_local_deadline()
        if store is not None and delivery_key:
            try:
                ready, reason = store.verify_reply_claim_ready(
                    delivery_key,
                    attempt_count=claimed_attempt,
                )
            except sqlite3.OperationalError as exc:
                _check_local_deadline()
                raise _FeishuReplySendDeferredError(
                    "reply claim readiness temporarily unavailable",
                    error_code=type(exc).__name__,
                ) from exc
            if not ready:
                raise _FeishuReplySendBlockedError(
                    f"reply claim no longer ready: {reason}",
                    reason=reason or "reply_claim_superseded",
                )
        # Re-check wall clock and original monotonic deadline AFTER SQLite read
        # (including any lock wait) immediately before returning to transport.
        _check_local_deadline()

    def check() -> None:
        # Run potentially blocking authorization BEFORE the final TTL & claim check
        # so an expiry or concurrent purge during authorization still blocks send.
        if authorize is not None:
            authorize(record)
        _verify_deadline_and_claim()

    return check


def _reply_response_outcome_unknown(response: Any) -> bool:
    code = _dict(response).get("code")
    return not (type(code) is int and code != 0)


def _is_explicit_client_http_error(http_status: Any) -> bool:
    return (
        isinstance(http_status, int)
        and not isinstance(http_status, bool)
        and 400 <= http_status <= 499
        and http_status != 408
    )


def _reply_exception_outcome_unknown(exc: Exception) -> bool:
    if isinstance(exc, (ValueError, FeishuAuthError, FeishuPermissionError, FeishuRateLimitError)):
        return False
    if isinstance(exc, FeishuPermanentError):
        response = exc.response if isinstance(exc.response, dict) else {}
        if (
            exc.code is not None
            or str(response.get("local_error_code") or "")
            or _is_explicit_client_http_error(response.get("http_status"))
        ):
            return False
    return True


def _reply_exception_is_retryable(exc: Exception) -> bool:
    if isinstance(exc, (FeishuTransientError, FeishuRateLimitError)):
        return True
    if isinstance(exc, FeishuPermanentError):
        response = exc.response if isinstance(exc.response, dict) else {}
        if str(response.get("local_error_code") or ""):
            return False
        if exc.code is not None or _is_explicit_client_http_error(response.get("http_status")):
            return False
        return True
    if isinstance(
        exc,
        (FeishuAuthError, FeishuPermissionError, ValueError),
    ):
        return False
    return True


def _card_permanent_failure_allows_fallback(exc: FeishuPermanentError) -> bool:
    return permanent_failure_allows_fallback(exc, too_large_code=FEISHU_REPLY_TOO_LARGE)


def _inbound_render_route(inbound_result: dict[str, Any]) -> str | None:
    direct = _first_text(inbound_result.get("render_route"))
    if direct:
        return direct
    meta = _dict(inbound_result.get("meta"))
    bot_config = _dict(meta.get("bot", meta.get("assistant")))
    return _first_text(bot_config.get("route"))


def _inbound_reply_route(inbound_result: dict[str, Any]) -> str:
    meta = _dict(inbound_result.get("meta"))
    if str(meta.get("reply_route") or "").strip() == ANALYSIS_REPLY_ROUTE:
        return ANALYSIS_REPLY_ROUTE
    if str(meta.get("sensitivity") or "").strip() not in ("", "none"):
        return ANALYSIS_REPLY_ROUTE
    route = str(_inbound_render_route(inbound_result) or "").strip()
    if route.startswith("analysis"):
        return ANALYSIS_REPLY_ROUTE
    data = _dict(inbound_result.get("data"))
    decision = _dict(data.get("decision"))
    reason = str(decision.get("reason") or "").strip()
    if reason.startswith("analysis_"):
        return ANALYSIS_REPLY_ROUTE
    return DETERMINISTIC_REPLY_ROUTE


def _reply_render_status(
    envelope: dict[str, Any],
    *,
    uuid: str | None,
    fallback_used: bool,
) -> dict[str, Any]:
    render_meta = _dict(envelope.get("render_meta"))
    transport = (
        _dict(envelope.get("fallback"))
        if fallback_used
        else _dict(envelope.get("transport"))
    )
    content = _dict(transport.get("content"))
    effective_uuid = f"{uuid}:fallback" if fallback_used and uuid else uuid
    request_payload: dict[str, Any] = {
        "msg_type": str(transport.get("msg_type") or ""),
        "content": json.dumps(content, ensure_ascii=False),
        "reply_in_thread": bool(envelope.get("reply_in_thread")),
    }
    if effective_uuid:
        request_payload["uuid"] = str(effective_uuid)
    out: dict[str, Any] = {
        "mode": str(envelope.get("render_mode") or "text"),
        "renderer_version": render_meta.get("renderer_version"),
        "card_schema": render_meta.get("card_schema"),
        "request_body_bytes": len(json.dumps(request_payload, ensure_ascii=False).encode("utf-8")),
        "source_sha256": render_meta.get("source_sha256"),
        "rendered_sha256": render_meta.get("rendered_sha256"),
        "markdown_table_detected": bool(render_meta.get("markdown_table_detected")),
        "truncated": bool(render_meta.get("truncated")),
        "fallback_used": bool(fallback_used),
    }
    return {key: value for key, value in out.items() if value is not None}


def _record_reply_receipt(
    *,
    inbound: dict[str, Any],
    settings: FeishuWsSettings,
    reply_status: dict[str, Any],
) -> None:
    if not bool(reply_status.get("attempted")):
        return
    data = _inbound_message_data(inbound)
    if data is None:
        return
    command_id = _inbound_command_id(_inbound_result(data))
    if not command_id:
        return
    receipt = _reply_receipt_payload(data=data, reply_status=reply_status)
    if not receipt:
        return
    try:
        InboundAuditStore(settings.audit_db).merge_response_data(
            command_id=command_id,
            data={"reply": receipt},
            reply_delivery_key=_first_text(reply_status.get("delivery_key")),
        )
    except Exception:
        LOG.warning("failed to persist Feishu WebSocket reply receipt to inbound audit", exc_info=True)


def _reply_receipt_payload(*, data: dict[str, Any], reply_status: dict[str, Any]) -> dict[str, Any]:
    request = _dict(data.get("request"))
    outbound_message_id = _first_text(reply_status.get("outbound_message_id"))
    receipt: dict[str, Any] = {
        "schema_version": "feishu-reply-receipt-v1",
        "attempted": bool(reply_status.get("attempted")),
        "ok": bool(reply_status.get("ok")),
        "reason": _first_text(reply_status.get("reason")),
        "channel": _first_text(request.get("channel"), "feishu"),
        "provider": FEISHU_APP_NOTIFICATION_PROVIDER,
        "message_id": outbound_message_id,
        "outbound_message_id": outbound_message_id,
    }
    if outbound_message_id and bool(reply_status.get("ok")):
        receipt["delivery_confirmed"] = True
    error_code = _first_text(reply_status.get("error_code"))
    if error_code:
        receipt["error_code"] = error_code
    render = _dict(reply_status.get("render"))
    if render:
        receipt["render"] = render
    provider_response_code = reply_status.get("provider_response_code")
    if isinstance(provider_response_code, int):
        receipt["provider_response_code"] = provider_response_code
    return {key: value for key, value in receipt.items() if value is not None}


def _reply_api_message_id(api_response: Any) -> str | None:
    message_id = _dict(_dict(api_response).get("data")).get("message_id")
    return message_id.strip() if isinstance(message_id, str) and message_id.strip() else None


def _reply_api_success(api_response: Any) -> bool:
    response = _dict(api_response)
    code = response.get("code")
    return type(code) is int and code == 0 and _reply_api_message_id(response) is not None


def _reply_api_code(api_response: Any) -> int | None:
    code = _dict(api_response).get("code")
    if isinstance(code, int):
        return code
    if isinstance(code, str) and code.strip().lstrip("-").isdigit():
        return int(code)
    return None


def _duration_ms(started: float, finished: float) -> int:
    return max(0, int(round((float(finished) - float(started)) * 1000)))


def _event_ref(payload: dict[str, Any]) -> str:
    event = _dict(payload.get("event"))
    message = _dict(event.get("message"))
    header = _dict(payload.get("header"))
    raw = _first_text(message.get("message_id"), header.get("event_id"), payload.get("uuid"), "missing")
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()[:12]


def _message_id_from_inbound_data(data: dict[str, Any]) -> str | None:
    request_raw = data.get("request")
    request = cast(dict[str, Any], request_raw) if isinstance(request_raw, dict) else {}
    return _first_text(request.get("message_id"))


def _event_summary(payload: dict[str, Any]) -> dict[str, Any]:
    header = _dict(payload.get("header"))
    event = _dict(payload.get("event"))
    message = _dict(event.get("message"))
    return {
        "event_ref": _opaque_reference("event", _first_text(header.get("event_id"), message.get("message_id"))),
        "event_type": _first_text(header.get("event_type"), event.get("type")),
    }


def _status_only(payload: Any) -> dict[str, Any]:
    source = _dict(payload)
    allowed = {
        "attempted",
        "ok",
        "reason",
        "error_code",
        "provider_response_code",
        "message_ref",
        "outbound_message_id",
        "delivery_key",
        "emoji_type",
    }
    out = {key: source.get(key) for key in allowed if source.get(key) is not None}
    render = _dict(source.get("render"))
    if render:
        render_fields = {
            "mode",
            "renderer_version",
            "card_schema",
            "request_body_bytes",
            "source_sha256",
            "rendered_sha256",
            "markdown_table_detected",
            "truncated",
            "fallback_used",
        }
        out["render"] = {key: render.get(key) for key in render_fields if render.get(key) is not None}
    return out


def _opaque_reference(kind: str, value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return f"{kind}:sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _load_bot_behavior_config(*, config_path: str | None) -> dict[str, Any]:
    explicit_config_path = bool(config_path is not None and str(config_path).strip())
    try:
        _path, cfg = load_bot_config(config_path=config_path, missing_ok=not explicit_config_path)
    except AgentToolError:
        if explicit_config_path:
            raise
        return {}
    if cfg:
        return cfg
    return cfg


def _normalize_ack_reaction(value: Any) -> str:
    emoji_type = str(value or "").strip()
    if not emoji_type:
        return ""
    if any(char.islower() for char in emoji_type) and any(char.isupper() for char in emoji_type):
        return emoji_type
    return emoji_type.upper()


@contextmanager
def _single_instance_lock(lock_path: str | os.PathLike[str] | None) -> Any:
    with single_instance_lock(
        lock_path,
        busy_message="another Feishu WebSocket inbound client is already running",
    ):
        yield
