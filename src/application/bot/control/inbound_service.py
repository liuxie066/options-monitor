from __future__ import annotations

import inspect
import json
import secrets
import threading
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from src.application.account_config import accounts_from_config
from src.application.agent_tool_config import load_runtime_config
from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response, mask_path
from src.application.analysis.live_runtime import (
    PromptAnalysisOutcome,
    format_analysis_failure_message,
    is_analysis_enabled,
    run_prompt_analysis,
)
from src.application.bot.channel_facade import build_analysis_session_identity, cancel_channel_analysis
from src.application.bot.config_scope import BotConfigScopeError, resolve_replay_authorization
from src.application.bot.contracts import AppResult, ExecutionContract, new_id
from src.application.bot.host_store import BotHostStore
from src.application.analysis_routing import (
    ANALYSIS_REPLY_ROUTE,
    PROMPT_NOT_OPEN_TEXT,
    REDACTED_ANALYSIS_CONTROL,
    UNKNOWN_PRIVATE_HELP_TEXT,
    SensitivityKind,
    analysis_control_replacement,
    classify_sensitive_routing,
    is_sensitive_audit_row,
    is_valid_sha256_hex,
    parse_strict_prompt,
    redacted_placeholder_for,
    sanitize_sensitive_audit_response,
    sanitize_sensitive_control_payload,
    sha256_utf8,
)
from src.application.bot.control.audit import InboundAuditStore, build_command_id, utc_now_iso
from src.application.bot.control.capability_catalog import commands_by_intent
from src.application.bot.control.command_parser import parse_bot_control_command
from src.application.bot.control.contracts import BotInboundRequest, ControlCommand
from src.application.bot.control.inbound_control import ControlExecution, ExecuteToolFn, execute_explicit_control
from src.application.bot.control.monitor_run_operations import _load_market_runtime_config, _resolve_market
from src.application.bot.control.operation_store import InboundOperationStore
from src.application.bot.control.permission_response import parse_permission_response
from src.application.bot.control.policy import enforce_sender_allowed
from src.application.bot.control.renderer import render_inbound_text
from src.application.tool_execution import execute_tool


ParseCommandFn = Callable[[str, Callable[[], date] | None], ControlCommand | None]
PromptAnalysisRunner = Callable[..., PromptAnalysisOutcome]
_ANALYSIS_AUDIT_RESERVE_SEC = 25.0
_ANALYSIS_MAX_PROMPT_WALL_SEC = 155.0
_ACCOUNT_SCOPED_COMMANDS = frozenset(
    command
    for intent_name in (
        "position_query",
        "assigned_stock_position_query",
        "option_performance_report",
        "monitor_run_now",
    )
    for command in commands_by_intent()[intent_name]
)


def handle_bot_request(
    request: BotInboundRequest,
    *,
    audit_store: InboundAuditStore | None = None,
    execute_tool_fn: ExecuteToolFn = execute_tool,
    allowed_senders: str | None = None,
    now_fn: Callable[[], date] | None = None,
    parse_command_fn: ParseCommandFn | None = None,
    analysis_runner: PromptAnalysisRunner | None = None,
    analysis_enabled: bool | None = None,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    if request.received_monotonic is None:
        request = replace(request, received_monotonic=time.monotonic())
    has_trusted_sender_id = (
        isinstance(request.sender_id, str)
        and bool(request.sender_id)
        and request.sender_id == request.sender_id.strip()
    )
    has_trusted_conversation_id = (
        request.conversation_id is None
        or (
            isinstance(request.conversation_id, str)
            and bool(request.conversation_id)
            and request.conversation_id == request.conversation_id.strip()
        )
    )
    normalized_request = _normalize_request(request)
    is_private_direct = (
        normalized_request.chat_kind == "private"
        and normalized_request.origin == "direct_text"
        and has_trusted_sender_id
        and has_trusted_conversation_id
    )
    store = audit_store or InboundAuditStore(
        normalized_request.audit_db,
        deadline_monotonic=normalized_request.received_monotonic + 180,
    )

    # Conservative sensitive classification MUST run before any audit/claim/control write.
    sensitivity = classify_sensitive_routing(
        text=normalized_request.text,
        native_text=normalized_request.native_text,
    )
    if sensitivity == "none" and normalized_request.payload_sensitivity != "none":
        sensitivity = normalized_request.payload_sensitivity
    has_trusted_native_text = (
        isinstance(normalized_request.native_text, str) and bool(normalized_request.native_text)
    )
    raw_text_sha256 = (
        sha256_utf8(normalized_request.native_text)
        if (sensitivity != "none" and has_trusted_native_text)
        else None
    )

    command_id = build_command_id(
        channel=normalized_request.channel,
        sender_id=normalized_request.sender_id,
        message_id=normalized_request.message_id,
        text=raw_text_sha256 if raw_text_sha256 is not None else normalized_request.text,
    )

    # If sensitive text cannot be excluded and we have no trusted complete raw text,
    # reject immediately with zero persistence (no NULL/forged digest row, no claim/control row).
    if sensitivity != "none" and raw_text_sha256 is None:
        return _untrusted_sensitive_rejection(
            command_id=command_id,
            request=normalized_request,
            audit_db=store.path,
        )

    sender_error: AgentToolError | None = None
    try:
        sender_decision = enforce_sender_allowed(
            channel=normalized_request.channel,
            sender_id=normalized_request.sender_id,
            allowed_senders=allowed_senders,
        )
    except AgentToolError as err:
        sender_error = err
        if time.monotonic() >= normalized_request.received_monotonic + 180:
            return _attach_sensitive_reply_meta(
                _error_response(command_id=command_id, request=normalized_request, err=err, audit_db=store.path),
                sensitivity=sensitivity,
            )

    try:
        existing = store.find_by_message(
            channel=normalized_request.channel,
            message_id=normalized_request.message_id,
            command_id=command_id,
        )
    except AgentToolError as err:
        return _attach_sensitive_reply_meta(
            _error_response(
                command_id=command_id,
                request=normalized_request,
                err=sender_error or err,
                audit_db=store.path,
            ),
            sensitivity=sensitivity,
        )

    if sender_error is not None:
        response = _attach_sensitive_reply_meta(
            _error_response(
                command_id=command_id,
                request=normalized_request,
                err=sender_error,
                audit_db=store.path,
            ),
            sensitivity=sensitivity,
        )
        if existing is not None:
            # Current authorization failed (including revocation): never return or leak prior state.
            store.mark_duplicate(
                command_id=str(existing.get("command_id") or ""),
                sender_id=normalized_request.sender_id,
                decision="denied",
            )
            return response
        return _record_and_return(
            store=store,
            request=normalized_request,
            command_id=command_id,
            created_at=utc_now_iso(),
            command=None,
            control=None,
            decision="analysis_denied" if sensitivity != "none" else "denied",
            response=response,
            error_code=sender_error.code,
            sensitivity=sensitivity,
            raw_text_sha256=raw_text_sha256,
        )

    if existing is not None:
        return _replay_existing(
            store,
            normalized_request,
            existing,
            command_id=command_id,
            sensitivity=sensitivity,
            raw_text_sha256=raw_text_sha256,
            is_private_direct=is_private_direct,
        )

    has_verified_scope = False
    try:
        authorization = resolve_replay_authorization(normalized_request)
        has_verified_scope = bool(authorization.get("scope"))
    except (AgentToolError, BotConfigScopeError, OSError, ValueError):
        # Deterministic first requests remain usable, but NEVER for analysis or analysis control.
        reply_ctx = normalized_request.reply_context if isinstance(normalized_request.reply_context, dict) else {}
        authorization = {
            **normalized_request.public_payload(),
            "bot_config_path": normalized_request.bot_config_path,
            "scope": None,
            "transport_identity": reply_ctx.get("reply_sender_identity"),
        }
        if normalized_request.channel == "wechat" and reply_ctx.get("binding_generation"):
            authorization["binding_generation"] = str(reply_ctx["binding_generation"])
        authorization.pop("schema_version", None)
    has_verified_analysis_scope = has_verified_scope and (
        normalized_request.channel != "wechat" or bool(authorization.get("binding_generation"))
    )
    normalized_request = replace(normalized_request, replay_authorization=authorization)

    created_at = utc_now_iso()
    audit_request = normalized_request
    placeholder = _claim_response(normalized_request, command_id, store, status="processing")
    record = _audit_record(
        request=normalized_request,
        command_id=command_id,
        created_at=created_at,
        command=None,
        control=None,
        decision="processing",
        response=placeholder,
        sensitivity=sensitivity,
        raw_text_sha256=raw_text_sha256,
    )
    remaining = max(0.0, normalized_request.received_monotonic + 180 - time.monotonic())
    record["execution_expires_at_utc"] = (datetime.now(timezone.utc) + timedelta(seconds=remaining)).isoformat()
    claim_source_text = normalized_request.native_text if has_trusted_native_text else normalized_request.text
    if claim_source_text:
        record["_claim_text_sha256"] = sha256_utf8(claim_source_text)
    try:
        claim = store.claim_message(record)
    except AgentToolError as err:
        response = _error_response(command_id=command_id, request=normalized_request, err=err, audit_db=store.path)
        is_analysis_control_conflict = (
            err.code == "PERMISSION_DENIED"
            and "analysis control" in str(err.message or "").lower()
        )
        if is_analysis_control_conflict:
            effective_sens: SensitivityKind = sensitivity if sensitivity != "none" else "analysis_control"
            return _attach_sensitive_reply_meta(
                _suppress_conflict_delivery(response, reason="analysis_control_conflict"),
                sensitivity=effective_sens,
            )
        return _attach_sensitive_reply_meta(response, sensitivity=sensitivity)
    if not claim["claimed"]:
        return _replay_existing(
            store,
            normalized_request,
            claim["existing"],
            command_id=command_id,
            sensitivity=sensitivity,
            raw_text_sha256=raw_text_sha256,
            is_private_direct=is_private_direct,
        )
    token = claim["token"]
    command: ControlCommand | None = None
    control: ControlExecution | None = None
    decision = "unknown"
    error_code: str | None = None
    business_started = False

    try:
        try:
            _check_request_deadline(normalized_request)

            # 1. Priority 1: Complete Feishu analysis cancellation / replacement outer syntax.
            replacement: str | None = None
            is_trusted_private_direct = (
                is_private_direct
                and isinstance(normalized_request.native_message_id, str)
                and bool(normalized_request.native_message_id)
                and normalized_request.native_message_id == normalized_request.native_message_id.strip()
                and has_trusted_native_text
            )
            if normalized_request.channel == "feishu" and is_trusted_private_direct:
                replacement = analysis_control_replacement(normalized_request.native_text)

            handled = False
            effective_request = normalized_request
            prompt_source_text: str | None = normalized_request.native_text if has_trusted_native_text else None

            if replacement is not None:
                business_started = True
                if not has_verified_analysis_scope:
                    raise AgentToolError(
                        code="CHANNEL_NOT_READY",
                        message="当前分析作用域不可用，本次未取消或替换。",
                    )
                outcome = cancel_channel_analysis(
                    request=normalized_request,
                    audit_store=store,
                    claim_command_id=command_id,
                    claim_token=token,
                )
                if not replacement or outcome["status"] in {"not_ready", "already_processed"}:
                    message = {
                        "cancelled": "已请求取消当前分析；迟到结果不会作为新回答提交。",
                        "completed": "该分析已完成，已提交的回复不会撤回。",
                        "no_active_run": "当前没有正在运行的分析。",
                        "already_processed": "原消息已经处理，本次未再次取消或替换。",
                        "not_ready": "当前分析作用域不可用，本次未取消或替换。",
                    }[outcome["status"]]
                    response = build_response(
                        tool_name="bot.handle",
                        ok=outcome["status"] not in {"not_ready", "already_processed"},
                        data={
                            "command_id": command_id,
                            "request": normalized_request.public_payload(),
                            "decision": {"allowed": True, "reason": "analysis_control"},
                            "response_text": message,
                            "analysis_control": {
                                key: outcome[key]
                                for key in ("status", "target_run_id", "target_run_ids", "cancelled_run_ids")
                                if key in outcome
                            },
                        },
                        meta={"audit_db": mask_path(store.path)},
                    )
                    decision = "analysis_control"
                    handled = True
                else:
                    # Replacement segment: apply strict /prompt routing before command parser.
                    effective_request = replace(normalized_request, text=replacement.strip())
                    prompt_source_text = replacement

            # 2. Priority 2: Reserved /prompt routing BEFORE command_parser.
            if not handled:
                prompt_match = parse_strict_prompt(
                    prompt_source_text if prompt_source_text is not None else effective_request.text
                )
                if prompt_match.kind != "none":
                    if (
                        prompt_match.kind == "prompt_question"
                        and is_trusted_private_direct
                    ):
                        if not has_verified_analysis_scope:
                            raise AgentToolError(
                                code="CHANNEL_NOT_READY",
                                message="当前分析作用域不可用，本次未执行。",
                            )
                        if not is_analysis_enabled(explicit=analysis_enabled):
                            response = _analysis_prompt_not_open_response(
                                normalized_request,
                                command_id=command_id,
                                audit_db=store.path,
                            )
                            decision = "analysis_prompt_not_open"
                        else:
                            business_started = True
                            response, decision, error_code = _execute_live_prompt_analysis(
                                normalized_request,
                                question=str(prompt_match.question or ""),
                                command_id=command_id,
                                audit_db=store.path,
                                analysis_runner=analysis_runner,
                                stop_event=stop_event,
                            )
                    elif is_private_direct:
                        response = _help_response(
                            normalized_request,
                            command_id=command_id,
                            audit_db=store.path,
                            reason="analysis_help",
                        )
                        decision = "analysis_help"
                    else:
                        response = _silent_response(
                            normalized_request,
                            command_id=command_id,
                            audit_db=store.path,
                            reason="analysis_ignored",
                        )
                        decision = "analysis_ignored"
                    handled = True

            # 3. Priority 3: Explicit deterministic commands and permission responses.
            if not handled:
                # Non-private or non-direct sensitive events (e.g. <at>/prompt ...</at> /help or control lookalikes)
                # must never fall through to deterministic command parsing or execution.
                if sensitivity != "none" and replacement is None:
                    if is_private_direct:
                        response = _help_response(
                            normalized_request,
                            command_id=command_id,
                            audit_db=store.path,
                            reason="analysis_help",
                        )
                        decision = "analysis_help"
                    else:
                        response = _silent_response(
                            normalized_request,
                            command_id=command_id,
                            audit_db=store.path,
                            reason="analysis_ignored",
                        )
                        decision = "analysis_ignored"
                    handled = True

            if not handled:
                command = _parse_command(
                    effective_request,
                    store=store,
                    now_fn=now_fn,
                    parse_command_fn=parse_command_fn,
                )
                _check_request_deadline(normalized_request)
                if command is not None:
                    business_started = True
                    control = execute_explicit_control(
                        command,
                        request=(
                            replace(effective_request, conversation_id=request.conversation_id)
                            if command.intent_name.startswith("attribution_")
                            else effective_request
                        ),
                        command_id=command_id,
                        operation_store=InboundOperationStore(store.path),
                        execute_tool_fn=execute_tool_fn,
                    )
                    response = _success_response(
                        command_id=command_id,
                        request=normalized_request,
                        control=control,
                        sender_decision=sender_decision.public_payload(),
                        audit_db=store.path,
                    )
                    decision = _decision_for_control(control)
                else:
                    # No legacy model fallback: unknown private -> Q3 help; group/unknown -> silent.
                    if is_private_direct:
                        response = _help_response(
                            normalized_request,
                            command_id=command_id,
                            audit_db=store.path,
                            reason="analysis_help" if replacement is not None else "unknown_private_help",
                        )
                        decision = "analysis_help" if replacement is not None else "help_fallback"
                    else:
                        response = _silent_response(
                            normalized_request,
                            command_id=command_id,
                            audit_db=store.path,
                            reason="ignored_non_private",
                        )
                        decision = "ignored_non_private"
        except AgentToolError as err:
            error_code = err.code
            response = _error_response(command_id=command_id, request=normalized_request, err=err, audit_db=store.path)
            decision = _decision_for_error(err)

        # Finalization is outside business-error handling; never INSERT/re-execute after failed CAS.
        response = _attach_sensitive_reply_meta(response, sensitivity=sensitivity)
        return _record_and_return(
            store=store,
            request=audit_request,
            command_id=command_id,
            created_at=created_at,
            command=command,
            control=control,
            decision=decision,
            response=response,
            error_code=error_code,
            claim_token=token,
            sensitivity=sensitivity,
            raw_text_sha256=raw_text_sha256,
        )
    except (Exception, KeyboardInterrupt, SystemExit) as exc:
        response = _claim_response(audit_request, command_id, store, status="incomplete", business_started=business_started)
        try:
            store.interrupt_message(command_id=command_id, token=token, response=response)
        except Exception:
            pass  # A durable processing claim still prevents replay if SQLite is unavailable.
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return response


def _replay_existing(
    store: InboundAuditStore,
    normalized_request: BotInboundRequest,
    existing: dict[str, Any],
    *,
    command_id: str,
    sensitivity: SensitivityKind = "none",
    raw_text_sha256: str | None = None,
    is_private_direct: bool = True,
) -> dict[str, Any]:
    existing_sensitive = is_sensitive_audit_row(
        raw_text=existing.get("raw_text"),
        decision=existing.get("decision"),
    )
    if str(existing.get("sender_id") or "") != normalized_request.sender_id:
        store.mark_duplicate(
            command_id=str(existing.get("command_id") or ""),
            sender_id=normalized_request.sender_id,
            decision="sender_conflict",
        )
        response = _error_response(
            command_id=command_id,
            request=normalized_request,
            err=AgentToolError(
                code="PERMISSION_DENIED",
                message="message_id was already used by a different sender",
            ),
            audit_db=store.path,
        )
        if existing_sensitive or sensitivity != "none":
            response = _attach_sensitive_reply_meta(
                _suppress_conflict_delivery(response, reason="sender_conflict"),
                sensitivity=_effective_conflict_sensitivity(existing, sensitivity=sensitivity),
            )
        return response
    try:
        current = resolve_replay_authorization(normalized_request)
        frozen = json.loads(existing.get("replay_authorization_json") or "null")
    except (AgentToolError, BotConfigScopeError, OSError, ValueError):
        current, frozen = None, None
    if not current or not isinstance(frozen, dict) or not frozen.get("scope") or frozen != current:
        store.mark_duplicate(
            command_id=str(existing.get("command_id") or ""),
            sender_id=normalized_request.sender_id,
            decision="scope_conflict",
        )
        response = _error_response(
            command_id=command_id,
            request=normalized_request,
            err=AgentToolError(code="CHANNEL_NOT_READY", message="原消息的作用域无法验证；请发送新消息。"),
            audit_db=store.path,
        )
        same_command_id = command_id == str(existing.get("command_id") or "")
        if (existing.get("execution_state") or "completed") == "completed":
            prior_response = _load_existing_response(existing)
            if existing_sensitive:
                existing_decision = str(existing.get("decision") or "").strip()
                effective_sensitivity = _effective_conflict_sensitivity(
                    existing,
                    sensitivity=sensitivity,
                )
                if same_command_id:
                    suppress_reason = (
                        "analysis_ignored"
                        if existing_decision == "analysis_ignored"
                        else "sensitive_idempotent_replay"
                    )
                    response = _attach_sensitive_reply_meta(
                        _suppress_scope_conflict_delivery(
                            response,
                            original_command_id=existing.get("command_id"),
                            reason=suppress_reason,
                        ),
                        sensitivity=effective_sensitivity,
                    )
                else:
                    response = _attach_sensitive_reply_meta(
                        _suppress_conflict_delivery(response, reason="scope_conflict"),
                        sensitivity=effective_sensitivity,
                    )
            elif sensitivity != "none":
                response = _attach_sensitive_reply_meta(
                    _suppress_conflict_delivery(response, reason="scope_conflict"),
                    sensitivity=sensitivity,
                )
            elif not _is_retired_model_audit_row(existing, prior_response):
                if _is_silent_ignored_audit_row(existing, prior_response):
                    response = _suppress_scope_conflict_delivery(
                        response,
                        original_command_id=existing.get("command_id"),
                        reason="ignored_non_private",
                    )
                elif _is_private_help_fallback_audit_row(existing, prior_response):
                    response = _suppress_scope_conflict_delivery(
                        response,
                        original_command_id=existing.get("command_id"),
                        reason="ignored_non_private" if not is_private_direct else "scope_conflict",
                    )
        elif (existing_sensitive or sensitivity != "none") and not same_command_id:
            response = _attach_sensitive_reply_meta(
                _suppress_conflict_delivery(response, reason="scope_conflict"),
                sensitivity=_effective_conflict_sensitivity(existing, sensitivity=sensitivity),
            )
        return response

    existing_digest = existing.get("raw_text_sha256")
    if existing_sensitive or sensitivity != "none" or existing_digest:
        current_digest = raw_text_sha256
        if current_digest is None and isinstance(normalized_request.native_text, str) and normalized_request.native_text:
            current_digest = sha256_utf8(normalized_request.native_text)
        digest_matches = False
        if existing_digest:
            digest_matches = (
                is_valid_sha256_hex(existing_digest)
                and current_digest is not None
                and existing_digest == current_digest
            )
        elif not existing_sensitive and sensitivity == "none":
            digest_matches = True
        if not digest_matches:
            store.mark_duplicate(
                command_id=str(existing.get("command_id") or ""),
                sender_id=normalized_request.sender_id,
                decision="payload_conflict",
            )
            response = _error_response(
                command_id=command_id,
                request=normalized_request,
                err=AgentToolError(
                    code="PERMISSION_DENIED",
                    message="原消息正文摘要不匹配或无法验证；请发送新消息。",
                ),
                audit_db=store.path,
            )
            response = _suppress_conflict_delivery(response, reason="payload_conflict")
            if existing_sensitive or sensitivity != "none":
                response = _attach_sensitive_reply_meta(
                    response,
                    sensitivity=_effective_conflict_sensitivity(existing, sensitivity=sensitivity),
                )
            return response

    store.mark_duplicate(
        command_id=str(existing.get("command_id") or ""),
        sender_id=normalized_request.sender_id,
    )
    state = existing.get("execution_state") or "completed"
    if state != "completed":
        status = "incomplete"
        if state == "processing":
            try:
                expires = datetime.fromisoformat(existing.get("execution_expires_at_utc") or "")
                if expires > datetime.now(timezone.utc):
                    status = "processing"
            except (TypeError, ValueError):
                pass
        return _claim_response(normalized_request, str(existing["command_id"]), store, status=status)
    return _duplicate_response(
        existing,
        sensitive=existing_sensitive,
        is_private_direct=is_private_direct,
    )


def _untrusted_sensitive_rejection(
    *,
    command_id: str,
    request: BotInboundRequest,
    audit_db: Any,
) -> dict[str, Any]:
    err = AgentToolError(
        code="UNTRUSTED_SENSITIVE_ORIGIN",
        message="消息来源或正文不可验证，本次未执行。",
    )
    return build_response(
        tool_name="bot.handle",
        ok=False,
        data={
            "command_id": command_id,
            "request": request.public_payload(),
            "decision": {"allowed": False, "reason": "analysis_untrusted_origin"},
            "response_text": "",
        },
        error=build_error_payload(err),
        meta={"audit_db": mask_path(audit_db), "persisted": False},
    )


def _analysis_prompt_not_open_response(
    request: BotInboundRequest,
    *,
    command_id: str,
    audit_db: Any,
) -> dict[str, Any]:
    return build_response(
        tool_name="bot.handle",
        ok=True,
        data={
            "command_id": command_id,
            "request": request.public_payload(),
            "decision": {"allowed": True, "reason": "analysis_prompt_not_open"},
            "status": "not_open",
            "response_text": PROMPT_NOT_OPEN_TEXT,
        },
        meta={"audit_db": mask_path(audit_db)},
    )


def _analysis_market_and_accounts(request: BotInboundRequest) -> tuple[str, tuple[str, ...]]:
    market = str(request.config_key or "").strip().upper()
    accounts: tuple[str, ...] = ()
    try:
        _path, cfg = load_runtime_config(
            config_key=request.config_key,
            config_path=request.config_path,
        )
        accounts = tuple(accounts_from_config(cfg, fallback=()))
        if market not in {"US", "HK"}:
            cfg_market = str(cfg.get("market") or "").strip().upper()
            if cfg_market in {"US", "HK"}:
                market = cfg_market
    except (AgentToolError, OSError, ValueError):
        pass
    if market not in {"US", "HK"}:
        auth_scope = str((request.replay_authorization or {}).get("scope") or "").lower()
        market = "HK" if "hk" in auth_scope and "us" not in auth_scope else "US"
    return market, accounts


def _invoke_prompt_runner(
    runner: PromptAnalysisRunner,
    *,
    question: str,
    market: str,
    real_account_labels: tuple[str, ...],
    run_id: str,
    wall_timeout_sec: float,
    cancel_event: threading.Event | None,
    cancel_check: Callable[[], bool] | None,
) -> PromptAnalysisOutcome:
    kwargs: dict[str, Any] = {
        "question": question,
        "market": market,
        "real_account_labels": real_account_labels,
    }
    optional_kwargs = {
        "run_id": run_id,
        "wall_timeout_sec": wall_timeout_sec,
        "cancel_event": cancel_event,
        "cancel_check": cancel_check,
    }
    try:
        params = inspect.signature(runner).parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        for key, value in optional_kwargs.items():
            if accepts_var_kw or key in params:
                kwargs[key] = value
    except (TypeError, ValueError):
        pass
    return runner(**kwargs)


def _execute_live_prompt_analysis(
    request: BotInboundRequest,
    *,
    question: str,
    command_id: str,
    audit_db: Any,
    analysis_runner: PromptAnalysisRunner | None,
    stop_event: threading.Event | None = None,
) -> tuple[dict[str, Any], str, str | None]:
    # Reserve audit/cleanup headroom so sandbox timeout never collides with the 180s request deadline.
    received_at = request.received_monotonic if request.received_monotonic is not None else time.monotonic()
    remaining_budget = (received_at + 180.0) - time.monotonic()
    effective_wall_timeout = min(_ANALYSIS_MAX_PROMPT_WALL_SEC, remaining_budget - _ANALYSIS_AUDIT_RESERVE_SEC)
    if effective_wall_timeout < 5.0:
        err_code = "ADAPTER_SANDBOX_TIMEOUT"
        err_text = format_analysis_failure_message(err_code)
        err = AgentToolError(code=err_code, message=err_text)
        response = build_response(
            tool_name="bot.handle",
            ok=False,
            data={
                "command_id": command_id,
                "request": request.public_payload(),
                "decision": {"allowed": True, "reason": "analysis_prompt_failed"},
                "status": "failed",
                "reason_code": err_code,
                "response_text": err_text,
            },
            error=build_error_payload(err),
            meta={"audit_db": mask_path(audit_db)},
        )
        return response, "analysis_prompt_failed", err_code

    market, real_accounts = _analysis_market_and_accounts(request)
    runner = analysis_runner or run_prompt_analysis
    run_id = secrets.token_hex(16)
    host_store: BotHostStore | None = None
    run_registered = False
    run_finished = False

    try:
        session_key, trusted_identity = build_analysis_session_identity(request)
        host_store = BotHostStore(audit_db)
        # Never persist user prompt plaintext in bot_runs; store only trusted identity metadata.
        contract = ExecutionContract(
            contract_id=new_id("contract"),
            request_id=command_id,
            scene_name="om_analysis_prompt",
            execution_environment="channel",
            input=dict(trusted_identity),
            policy={"read_only": True},
            decision_trace={"route": "analysis_prompt"},
        )
        host_store.start_run(run_id, contract=contract, session_key=session_key)
        run_registered = True
    except Exception:
        host_store = None
        run_registered = False

    def _is_cancelled() -> bool:
        if stop_event is not None and stop_event.is_set():
            return True
        if host_store is not None and run_registered:
            try:
                return bool(host_store.is_cancel_requested(run_id))
            except Exception:
                return False
        return False

    try:
        try:
            outcome = _invoke_prompt_runner(
                runner,
                question=question,
                market=market,
                real_account_labels=real_accounts,
                run_id=run_id,
                wall_timeout_sec=effective_wall_timeout,
                cancel_event=stop_event,
                cancel_check=_is_cancelled,
            )
        except Exception:
            code = "ANALYSIS_RUNNER_EXCEPTION"
            message = format_analysis_failure_message(code)
            outcome = PromptAnalysisOutcome(
                ok=False,
                status="failed",
                reason_code=code,
                response_text=message,
                run_id=run_id,
            )

        effective_run_id = outcome.run_id or run_id
        admission_state = "open"
        if host_store is not None and run_registered:
            desired = "commit" if (outcome.ok and outcome.status != "not_open") else "discard"
            try:
                admission_state = host_store.claim_admission_decision(run_id, desired)
            except Exception:
                admission_state = "cancel" if _is_cancelled() else desired

        if admission_state == "cancel" or outcome.status == "cancelled" or outcome.reason_code == "ADAPTER_RUN_CANCELLED":
            if host_store is not None and run_registered:
                try:
                    host_store.finish_run(
                        AppResult(
                            status="cancelled",
                            user_response="",
                            error={"code": "CANCELLED"},
                            request_id=command_id,
                            run_id=run_id,
                            ok=False,
                        )
                    )
                    run_finished = True
                except Exception:
                    pass
            cancelled_response = build_response(
                tool_name="bot.handle",
                ok=False,
                data={
                    "command_id": command_id,
                    "request": request.public_payload(),
                    "decision": {"allowed": True, "reason": "analysis_cancelled"},
                    "status": "cancelled",
                    "reason_code": "ADAPTER_RUN_CANCELLED",
                    "run_id": effective_run_id,
                    "response_text": "",
                },
                error=build_error_payload(AgentToolError(code="ADAPTER_RUN_CANCELLED", message="分析已取消。")),
                meta={
                    "audit_db": mask_path(audit_db),
                    "suppress_reply_delivery": True,
                    "suppress_reply_reason": "analysis_cancelled",
                },
            )
            return cancelled_response, "analysis_cancelled", "ADAPTER_RUN_CANCELLED"

        if outcome.status == "not_open":
            if host_store is not None and run_registered:
                try:
                    host_store.finish_run(
                        AppResult(
                            status="not_ready",
                            user_response="",
                            error={"code": "PRODUCTION_ENTRY_DISABLED"},
                            request_id=command_id,
                            run_id=run_id,
                            ok=False,
                        )
                    )
                    run_finished = True
                except Exception:
                    pass
            return (
                _analysis_prompt_not_open_response(request, command_id=command_id, audit_db=audit_db),
                "analysis_prompt_not_open",
                None,
            )

        if outcome.ok:
            if host_store is not None and run_registered:
                try:
                    host_store.finish_run(
                        AppResult(
                            status="answered",
                            user_response="",
                            request_id=command_id,
                            run_id=run_id,
                            ok=True,
                        )
                    )
                    run_finished = True
                except Exception:
                    pass
            response = build_response(
                tool_name="bot.handle",
                ok=True,
                data={
                    "command_id": command_id,
                    "request": request.public_payload(),
                    "decision": {"allowed": True, "reason": "analysis_prompt"},
                    "status": "completed",
                    "run_id": effective_run_id,
                    "response_text": outcome.response_text,
                },
                meta={"audit_db": mask_path(audit_db)},
            )
            return response, "analysis_prompt", None

        err_code = str(outcome.reason_code or "ANALYSIS_FAILED")
        err_text = str(outcome.response_text or format_analysis_failure_message(err_code))
        if host_store is not None and run_registered:
            try:
                host_store.finish_run(
                    AppResult(
                        status="failed",
                        user_response="",
                        error={"code": err_code},
                        request_id=command_id,
                        run_id=run_id,
                        ok=False,
                    )
                )
                run_finished = True
            except Exception:
                pass
        err = AgentToolError(code=err_code, message=err_text)
        response = build_response(
            tool_name="bot.handle",
            ok=False,
            data={
                "command_id": command_id,
                "request": request.public_payload(),
                "decision": {"allowed": True, "reason": "analysis_prompt_failed"},
                "status": "failed",
                "reason_code": err_code,
                "run_id": effective_run_id,
                "response_text": err_text,
            },
            error=build_error_payload(err),
            meta={"audit_db": mask_path(audit_db)},
        )
        return response, "analysis_prompt_failed", err_code
    finally:
        if host_store is not None and run_registered and not run_finished:
            try:
                host_store.finish_run(
                    AppResult(
                        status="cancelled" if _is_cancelled() else "failed",
                        user_response="",
                        error={"code": "ADAPTER_RUN_CANCELLED" if _is_cancelled() else "ANALYSIS_INTERRUPTED"},
                        request_id=command_id,
                        run_id=run_id,
                        ok=False,
                    )
                )
            except Exception:
                pass


def _help_response(
    request: BotInboundRequest,
    *,
    command_id: str,
    audit_db: Any,
    reason: str,
) -> dict[str, Any]:
    return build_response(
        tool_name="bot.handle",
        ok=True,
        data={
            "command_id": command_id,
            "request": request.public_payload(),
            "decision": {"allowed": True, "reason": reason},
            "status": "help",
            "response_text": UNKNOWN_PRIVATE_HELP_TEXT,
        },
        meta={"audit_db": mask_path(audit_db)},
    )


def _silent_response(
    request: BotInboundRequest,
    *,
    command_id: str,
    audit_db: Any,
    reason: str,
) -> dict[str, Any]:
    return build_response(
        tool_name="bot.handle",
        ok=True,
        data={
            "command_id": command_id,
            "request": request.public_payload(),
            "decision": {"allowed": True, "reason": reason},
            "status": "ignored",
            "response_text": "",
        },
        meta={"audit_db": mask_path(audit_db)},
    )


def _claim_response(
    request: BotInboundRequest,
    command_id: str,
    store: InboundAuditStore,
    *,
    status: str,
    business_started: bool = True,
) -> dict[str, Any]:
    code = "INBOUND_PROCESSING" if status == "processing" else "INBOUND_INCOMPLETE"
    message = (
        "原消息处理中，本次未再次执行，可稍后查询同一消息。"
        if status == "processing"
        else (
            "原消息业务结果未确认；本次未再次执行。请按 command_id 核查已有操作记录、工具读回和送达回执；未知时勿重新执行。"
            if business_started
            else "原消息未进入业务执行，但结果未保存完成；本次未再次执行，请先核查 command_id。"
        )
    )
    response = _error_response(
        command_id=command_id,
        request=request,
        err=AgentToolError(code=code, message=message),
        audit_db=store.path,
    )
    response["data"].update(status=status, response_text=message)
    response["meta"].update(idempotent_replay=True, original_command_id=command_id)
    return response


def _check_request_deadline(request: BotInboundRequest) -> None:
    if request.received_monotonic is not None and time.monotonic() >= request.received_monotonic + 180:
        raise AgentToolError(
            code="BUDGET_EXHAUSTED",
            message="请求等待或准备已超过总时间预算，本次未完成。请重新发起请求。",
        )


def _parse_command(
    request: BotInboundRequest,
    *,
    store: InboundAuditStore,
    now_fn: Callable[[], date] | None,
    parse_command_fn: ParseCommandFn | None,
) -> ControlCommand | None:
    if parse_command_fn is not None:
        return parse_command_fn(request.text, now_fn)
    try:
        command = parse_bot_control_command(
            request.text,
            now_fn=now_fn,
            accounts=_configured_accounts_for_command(request),
        )
    except AgentToolError as err:
        if isinstance(err.details, dict) and err.details.get("unknown_command") is True:
            return None
        raise
    if command is not None:
        return command
    permission_response = parse_permission_response(
        request.text,
        request=request,
        store=InboundOperationStore(store.path),
    )
    if permission_response is not None:
        return permission_response
    return None


def _configured_accounts_for_command(request: BotInboundRequest) -> list[str] | None:
    command = str(request.text or "").strip().split(maxsplit=1)[0].lower()
    if command not in _ACCOUNT_SCOPED_COMMANDS:
        return None
    try:
        if command in commands_by_intent()["monitor_run_now"]:
            market = _resolve_market({}, request=request, symbols=[])
            _path, cfg = _load_market_runtime_config(market, request=request)
        else:
            _path, cfg = load_runtime_config(
                config_key=request.config_key,
                config_path=request.config_path,
            )
        return accounts_from_config(cfg, fallback=())
    except (AgentToolError, OSError, ValueError):
        return None


def _success_response(
    *,
    command_id: str,
    request: BotInboundRequest,
    control: ControlExecution,
    sender_decision: dict[str, Any],
    audit_db: Any,
) -> dict[str, Any]:
    result = dict(control.result or {})
    operation_data = dict(result.get("data") or {}) if control.action_kind == "operation" else {}
    meta = dict(result.get("meta") or {}) if control.action_kind == "operation" else {}
    meta["audit_db"] = mask_path(audit_db)
    data: dict[str, Any] = {
        "command_id": command_id,
        "request": request.public_payload(),
        "control": control.public_payload(),
        "decision": {
            "allowed": True,
            "reason": control.reason,
            "sender": sender_decision,
        },
        "response_text": control.response_text,
    }
    if operation_data:
        data.update(operation_data)
        data["response_text"] = control.response_text
    if control.action_kind == "pending" and isinstance(control.result, dict):
        data.update(control.result)
    if control.action_kind == "tool":
        data["tool_call"] = {"tool_name": control.tool_name, "payload": dict(control.payload)}
        data["tool_result"] = control.result or {}
        tool_decision = result.get("_tool_decision")
        if isinstance(tool_decision, dict):
            data["decision"] = {**tool_decision, "sender": sender_decision}
    return build_response(
        tool_name=str(result.get("tool_name") or control.tool_name or "inbound.handle"),
        ok=bool(control.ok),
        data=data,
        error=control.error if not bool(control.ok) else None,
        warnings=result.get("warnings") if control.action_kind == "operation" else None,
        meta=meta,
    )


def _attach_sensitive_reply_meta(
    response: dict[str, Any],
    *,
    sensitivity: SensitivityKind,
) -> dict[str, Any]:
    if sensitivity == "none" or not isinstance(response, dict):
        return response
    meta = dict(response.get("meta") or {}) if isinstance(response.get("meta"), dict) else {}
    meta["reply_route"] = ANALYSIS_REPLY_ROUTE
    meta["sensitivity"] = sensitivity
    return {**response, "meta": meta}


def _record_and_return(
    *,
    store: InboundAuditStore,
    request: BotInboundRequest,
    command_id: str,
    created_at: str,
    command: ControlCommand | None,
    control: ControlExecution | None,
    decision: str,
    response: dict[str, Any],
    error_code: str | None = None,
    claim_token: str | None = None,
    sensitivity: SensitivityKind = "none",
    raw_text_sha256: str | None = None,
) -> dict[str, Any]:
    record = _audit_record(
        request=request,
        command_id=command_id,
        created_at=created_at,
        command=command,
        control=control,
        decision=decision,
        response=response,
        error_code=error_code,
        sensitivity=sensitivity,
        raw_text_sha256=raw_text_sha256,
    )
    if claim_token is None:
        try:
            store.record_result(record)
        except AgentToolError as err:
            return _error_response(command_id=command_id, request=request, err=err, audit_db=store.path)
    elif not store.complete_message(record, claim_token):
        raise AgentToolError(code="CONFIG_ERROR", message="inbound claim completion was not saved")
    return response


def _audit_record(
    *,
    request: BotInboundRequest,
    command_id: str,
    created_at: str,
    command: ControlCommand | None,
    control: ControlExecution | None,
    decision: str,
    response: dict[str, Any],
    error_code: str | None = None,
    sensitivity: SensitivityKind = "none",
    raw_text_sha256: str | None = None,
) -> dict[str, Any]:
    if sensitivity == "none":
        sensitivity = classify_sensitive_routing(text=request.text, native_text=request.native_text)
    if sensitivity == "none" and request.payload_sensitivity != "none":
        sensitivity = request.payload_sensitivity
    if sensitivity != "none" and raw_text_sha256 is None and isinstance(request.native_text, str) and request.native_text:
        raw_text_sha256 = sha256_utf8(request.native_text)
    is_sensitive = sensitivity != "none"
    persisted_raw_text = redacted_placeholder_for(sensitivity) if is_sensitive else request.text
    if is_sensitive:
        persisted_response = sanitize_sensitive_audit_response(response)
        persisted_tool_payload = None
        persisted_control = sanitize_sensitive_control_payload(control.public_payload()) if control else None
    else:
        persisted_response = response
        persisted_tool_payload = control.payload if control else None
        persisted_control = control.public_payload() if control else None
    return {
        "command_id": command_id,
        "channel": request.channel,
        "sender_id": request.sender_id,
        "conversation_id": request.conversation_id,
        "message_id": request.message_id,
        "raw_text": persisted_raw_text,
        "raw_text_sha256": raw_text_sha256,
        "parser": command.source if command else None,
        "intent_name": command.intent_name if command else None,
        "tool_name": control.tool_name if control else None,
        "tool_payload": persisted_tool_payload,
        "control": persisted_control,
        "decision": decision,
        "result_ok": bool(response.get("ok", False)),
        "error_code": error_code or _response_error_code(response),
        "response": persisted_response,
        "replay_authorization": request.replay_authorization,
        "created_at": created_at,
        "finished_at": utc_now_iso(),
    }


def _is_retired_model_audit_row(existing: dict[str, Any], response: Any) -> bool:
    if str(existing.get("intent_name") or "").strip().startswith("model_"):
        return True
    if str(existing.get("tool_name") or "").strip() == "inbound.model":
        return True
    raw_control = existing.get("control_json")
    if isinstance(raw_control, str) and raw_control:
        try:
            ctrl = json.loads(raw_control)
            if isinstance(ctrl, dict) and str(ctrl.get("intent_name") or "").strip().startswith("model_"):
                return True
        except Exception:
            pass
    if isinstance(response, dict):
        data = response.get("data")
        if isinstance(data, dict):
            if str(data.get("operation_type") or "").strip().startswith("model_"):
                return True
            ctrl_data = data.get("control")
            if isinstance(ctrl_data, dict) and str(ctrl_data.get("intent_name") or "").strip().startswith("model_"):
                return True
            resp_text = str(data.get("response_text") or "").lower()
            if "/confirm model" in resp_text or "/cancel model" in resp_text:
                return True
    return False


def _load_existing_response(existing: dict[str, Any]) -> Any:
    raw = str(existing.get("response_json") or "")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _suppressed_non_private_help_replay(
    existing: dict[str, Any],
    *,
    prior_response: Any = None,
    audit_db: Any | None = None,
) -> dict[str, Any]:
    cmd_id = existing.get("command_id")
    prior_meta = (
        prior_response.get("meta")
        if isinstance(prior_response, dict) and isinstance(prior_response.get("meta"), dict)
        else {}
    )
    audit_db_meta = prior_meta.get("audit_db")
    if audit_db_meta is None and audit_db is not None:
        audit_db_meta = mask_path(audit_db)
    return {
        "schema_version": (prior_response.get("schema_version") if isinstance(prior_response, dict) else None) or "1.0",
        "tool_name": "bot.handle",
        "ok": True,
        "data": {
            "command_id": cmd_id,
            "decision": {"allowed": True, "reason": "ignored_non_private"},
            "status": "ignored",
            "response_text": "",
        },
        "error": None,
        "meta": {
            **({"audit_db": audit_db_meta} if audit_db_meta is not None else {}),
            "idempotent_replay": True,
            "original_command_id": cmd_id,
            "suppress_reply_delivery": True,
            "suppress_reply_reason": "ignored_non_private",
        },
    }


def _suppress_conflict_delivery(
    response: dict[str, Any],
    *,
    reason: str,
) -> dict[str, Any]:
    data = dict(response.get("data") or {})
    data["response_text"] = ""
    response["data"] = data
    meta = dict(response.get("meta") or {})
    meta["suppress_reply_delivery"] = True
    meta["suppress_reply_reason"] = reason
    response["meta"] = meta
    return response


def _effective_conflict_sensitivity(
    existing: dict[str, Any],
    *,
    sensitivity: SensitivityKind,
) -> SensitivityKind:
    if sensitivity != "none":
        return sensitivity
    existing_decision = str(existing.get("decision") or "").strip()
    if (
        existing_decision == "analysis_control"
        or str(existing.get("raw_text") or "") == REDACTED_ANALYSIS_CONTROL
    ):
        return "analysis_control"
    return "analysis_prompt"


def _suppress_scope_conflict_delivery(
    response: dict[str, Any],
    *,
    original_command_id: Any,
    reason: str,
) -> dict[str, Any]:
    data = dict(response.get("data") or {})
    data["response_text"] = ""
    response["data"] = data
    meta = dict(response.get("meta") or {})
    meta["idempotent_replay"] = True
    meta["original_command_id"] = original_command_id
    meta["suppress_reply_delivery"] = True
    meta["suppress_reply_reason"] = reason
    response["meta"] = meta
    return response


def _is_silent_ignored_audit_row(existing: dict[str, Any], response: Any) -> bool:
    if str(existing.get("decision") or "").strip() in {"ignored_non_private", "analysis_ignored"}:
        return True
    if isinstance(response, dict) and bool(response.get("ok")):
        data = response.get("data")
        if isinstance(data, dict):
            decision = data.get("decision")
            if isinstance(decision, dict) and str(decision.get("reason") or "").strip() in {
                "ignored_non_private",
                "analysis_ignored",
            }:
                return True
            if str(data.get("status") or "").strip() == "ignored" and not str(data.get("response_text") or "").strip():
                return True
    return False


def _is_private_help_fallback_audit_row(existing: dict[str, Any], response: Any) -> bool:
    if str(existing.get("decision") or "").strip() == "help_fallback":
        return True
    if isinstance(response, dict):
        data = response.get("data")
        if isinstance(data, dict):
            decision = data.get("decision")
            if isinstance(decision, dict) and str(decision.get("reason") or "").strip() == "unknown_private_help":
                return True
    return False


def _duplicate_response(
    existing: dict[str, Any],
    *,
    sensitive: bool = False,
    is_private_direct: bool = True,
) -> dict[str, Any]:
    raw = str(existing.get("response_json") or "{}")
    try:
        response = json.loads(raw)
    except Exception:
        response = build_response(
            tool_name="inbound.handle",
            ok=False,
            error=build_error_payload(
                AgentToolError(
                    code="INTERNAL_ERROR",
                    message="failed to load prior inbound response for duplicate message",
                )
            ),
        )
    if _is_retired_model_audit_row(existing, response):
        cmd_id = existing.get("command_id")
        return {
            "schema_version": (response.get("schema_version") if isinstance(response, dict) else None) or "1.0",
            "tool_name": "bot.handle",
            "ok": False,
            "data": {
                "command_id": cmd_id,
                "status": "retired_read_only",
                "response_text": "",
            },
            "error": {
                "code": "UNSUPPORTED_OPERATION",
                "message": "模型切换入口已退役，历史模型切换预览只读，不再重发。",
            },
            "meta": {
                "idempotent_replay": True,
                "original_command_id": cmd_id,
                "suppress_reply_delivery": True,
                "retired_model_replay": True,
            },
        }
    if sensitive and isinstance(response, dict):
        # Analysis route replays return only status summary + command_id, never question/answer/preview or re-delivery.
        response = sanitize_sensitive_audit_response(response)
        data = dict(response.get("data") or {})
        data["command_id"] = data.get("command_id") or existing.get("command_id")
        data["response_text"] = ""
        response["data"] = data
        meta = dict(response.get("meta") or {})
        meta["suppress_reply_delivery"] = True
        response["meta"] = meta
    elif not is_private_direct and _is_private_help_fallback_audit_row(existing, response):
        return _suppressed_non_private_help_replay(existing, prior_response=response)
    if isinstance(response, dict):
        meta = dict(response.get("meta") or {})
        meta["idempotent_replay"] = True
        meta["original_command_id"] = existing.get("command_id")
        response["meta"] = meta
    return response


def _error_response(
    *,
    command_id: str,
    request: BotInboundRequest,
    err: AgentToolError,
    audit_db: Any | None = None,
) -> dict[str, Any]:
    error = build_error_payload(err)
    return build_response(
        tool_name="inbound.handle",
        ok=False,
        data={
            "command_id": command_id,
            "request": request.public_payload(),
            "response_text": render_inbound_text(intent=None, tool_result=None, error=error),
        },
        error=error,
        meta={"audit_db": mask_path(audit_db)} if audit_db is not None else {},
    )


def _response_error_code(response: dict[str, Any]) -> str | None:
    error = response.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or "") or None
    return None


def _decision_for_control(control: ControlExecution) -> str:
    if control.status == "unsupported":
        return "unsupported"
    if control.status == "preview_required":
        return "preview"
    if not control.ok:
        return "failed"
    return "allowed"


def _decision_for_error(err: AgentToolError) -> str:
    if err.code == "PERMISSION_DENIED":
        return "denied"
    if err.code == "NEEDS_CLARIFICATION":
        return "needs_clarification"
    return "failed"


def _normalize_request(request: BotInboundRequest) -> BotInboundRequest:
    channel = str(request.channel or "local").strip().lower() or "local"
    sender_id = str(request.sender_id or "").strip()
    conversation_id = str(request.conversation_id or "").strip() or f"{channel}:{sender_id}"
    return BotInboundRequest(
        text=str(request.text or "").strip(),
        sender_id=sender_id,
        channel=channel,
        message_id=str(request.message_id).strip() if request.message_id is not None and str(request.message_id).strip() else None,
        conversation_id=conversation_id,
        config_key=str(request.config_key or "").strip().lower() or None,
        config_path=str(request.config_path).strip() if request.config_path is not None and str(request.config_path).strip() else None,
        audit_db=str(request.audit_db).strip() if request.audit_db is not None and str(request.audit_db).strip() else None,
        bot_config_path=str(request.bot_config_path).strip() if request.bot_config_path is not None and str(request.bot_config_path).strip() else None,
        reply_context=dict(request.reply_context) if isinstance(request.reply_context, dict) else None,
        received_monotonic=request.received_monotonic,
        replay_authorization=dict(request.replay_authorization) if isinstance(request.replay_authorization, dict) else None,
        chat_kind=request.chat_kind,
        native_text=request.native_text,
        native_message_id=request.native_message_id,
        origin=request.origin,
        payload_sensitivity=request.payload_sensitivity,
    )


__all__ = ["ExecuteToolFn", "ParseCommandFn", "PromptAnalysisRunner", "handle_bot_request"]
