from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable
from typing import Any

from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tool_registry import get_tool_definition, pure_read_tool_names
from src.application.bot.control.config_loader import require_inbound_channel
from src.application.settings import build_effective_env

PURE_READ_TOOLS = pure_read_tool_names()


@dataclass(frozen=True)
class SenderDecision:
    allowed: bool
    reason: str
    matched_entry: str | None = None

    def public_payload(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "matched_entry": self.matched_entry,
        }


def check_sender_allowed(
    *,
    channel: str,
    sender_id: str,
    allowed_senders: str | None = None,
    require_local_allowlist: bool | None = None,
) -> SenderDecision:
    normalized_channel = str(channel or "").strip().lower() or "local"
    normalized_sender = str(sender_id or "").strip()
    raw = allowed_senders if allowed_senders is not None else _default_allowed_senders(normalized_channel)
    entries = _parse_allowed_entries(raw)

    if normalized_channel == "local" and not _truthy_env("OM_INBOUND_REQUIRE_ALLOWLIST", require_local_allowlist):
        return SenderDecision(allowed=True, reason="local_channel_allowed")

    if not normalized_sender:
        return SenderDecision(allowed=False, reason="missing_sender")

    for entry_channel, entry_sender, original in entries:
        channel_ok = entry_channel == "*" or entry_channel == normalized_channel
        sender_ok = entry_sender == "*" or entry_sender == normalized_sender
        if channel_ok and sender_ok:
            return SenderDecision(allowed=True, reason="matched_allowlist", matched_entry=original)

    return SenderDecision(allowed=False, reason="sender_not_allowed")


def enforce_sender_allowed(*, channel: str, sender_id: str, allowed_senders: str | None = None) -> SenderDecision:
    decision = check_sender_allowed(channel=channel, sender_id=sender_id, allowed_senders=allowed_senders)
    if not decision.allowed:
        raise AgentToolError(
            code="PERMISSION_DENIED",
            message="sender is not allowed to use Bot control",
            hint="Set OM_FEISHU_BOT_USER_OPEN_ID or OM_FEISHU_BOT_ALLOWED_OPEN_IDS.",
            details=decision.public_payload(),
        )
    return decision


def enforce_tool_allowed(tool_name: str) -> dict[str, Any]:
    name = str(tool_name or "").strip()
    definition = get_tool_definition(name)
    if definition is None:
        raise AgentToolError(code="INPUT_ERROR", message=f"unknown inbound tool: {name}")
    if name not in PURE_READ_TOOLS:
        raise AgentToolError(
            code="PERMISSION_DENIED",
            message=f"{name} is not allowed through read-only control",
            hint="Only pure-read tools are enabled for inbound/agent control.",
            details={"allowed_tools": sorted(PURE_READ_TOOLS), "source": "inbound"},
        )
    risk_level = definition.risk_level or ("local_write" if definition.side_effects else "read_only")
    if risk_level != "read_only" or definition.side_effects or definition.requires_confirm:
        raise AgentToolError(
            code="PERMISSION_DENIED",
            message=f"{name} is not a pure-read tool",
            details={
                "risk_level": risk_level,
                "side_effects": list(definition.side_effects),
                "requires_confirm": bool(definition.requires_confirm),
                "source": "inbound",
            },
        )
    return {
        "allowed": True,
        "tool_name": name,
        "risk_level": risk_level,
        "reason": "pure_read_whitelist",
        "source": "inbound",
    }


def _default_allowed_senders(channel: str) -> str:
    env = build_effective_env().values
    if channel == "feishu":
        allowed = _parse_open_ids(env.get("OM_FEISHU_BOT_ALLOWED_OPEN_IDS"))
        if not allowed:
            allowed = _parse_open_ids(env.get("OM_FEISHU_BOT_USER_OPEN_ID"))
        return ",".join(f"feishu:{item}" for item in allowed)
    return ""


def _parse_open_ids(value: str | None) -> list[str]:
    out: list[str] = []
    for raw in str(value or "").split(","):
        item = raw.strip()
        if item and item not in out:
            out.append(item)
    return out


def _parse_allowed_entries(raw: str | None) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for piece in str(raw or "").replace("\n", ",").replace(";", ",").split(","):
        original = piece.strip()
        if not original:
            continue
        if ":" in original:
            channel, sender = original.split(":", 1)
        else:
            channel, sender = "*", original
        channel = channel.strip().lower() or "*"
        sender = sender.strip()
        if sender:
            out.append((channel, sender, original))
    return out


def _truthy_env(name: str, explicit: bool | None) -> bool:
    if explicit is not None:
        return bool(explicit)
    value = str(build_effective_env().get(name) or "").strip().lower()
    return value in {"1", "true", "yes", "y", "on"}


class ReplyAuthorizationError(ValueError):
    """A local authorization block is not an ambiguous provider outcome."""

    def __init__(
        self,
        message: str,
        *,
        provider_attempted: bool = False,
        error_code: str | None = None,
        revoked: bool = True,
    ):
        super().__init__(message)
        self.provider_attempted = provider_attempted
        self.error_code = error_code
        self.revoked = bool(revoked)


_TEMPORARY_CHANNEL_ERROR_CODES = frozenset(
    {"CHANNEL_DISABLED", "CHANNEL_RECEIVE_DISABLED", "CHANNEL_PLUGIN_NOT_INSTALLED"}
)


def _reject_nonfinite_json(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _is_temporary_io_error(exc: BaseException, *, scope_error_cls: type[BaseException]) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, OSError) and not isinstance(cur, FileNotFoundError):
            return True
        if isinstance(cur, scope_error_cls) and getattr(cur, "temporary", False):
            return True
        cur = cur.__cause__
    return False


def check_reply_authorization(record: dict[str, Any], *, channel: str,
                              current_allowed_senders: Callable[[], str | None],
                              config_key: str | None, config_path: str | None,
                              bot_config_path: str | None, transport_identity: str | None = None,
                              allow_unscoped: bool = False) -> None:
    from pathlib import Path
    from src.application.bot.config_scope import BotConfigScopeError, resolve_replay_authorization, reply_destination
    from src.application.bot.control.contracts import BotInboundRequest

    try:
        require_inbound_channel(channel, bot_config_path)
        frozen = json.loads(record.get("authorization_json") or "null")
        if not isinstance(frozen, dict) or frozen.get("channel") != channel:
            raise ValueError("reply identity unavailable")
        if frozen.get("transport_identity") != transport_identity:
            raise ValueError("reply sender identity changed")
        enforce_sender_allowed(channel=channel, sender_id=str(frozen.get("sender_id") or ""),
                               allowed_senders=current_allowed_senders())
        payload = json.loads(record.get("payload_json") or "null", parse_constant=_reject_nonfinite_json)
        if not isinstance(payload, dict):
            raise ValueError("reply payload unavailable")
        if frozen.get("destination") != reply_destination(channel, payload):
            raise ValueError("reply destination changed")
        if channel == "feishu" and payload.get("message_id") != frozen.get("message_id"):
            raise ValueError("reply message identity changed")
        if channel == "wechat" and payload.get("to_user_id") != frozen.get("sender_id"):
            raise ValueError("reply recipient identity changed")
        reply_ctx: dict[str, Any] = {"reply_sender_identity": transport_identity}
        wechat_chat_key: str | None = None
        if channel == "wechat":
            if payload.get("group_id"):
                reply_ctx["group_id"] = payload.get("group_id")
            wechat_chat_key = str(payload.get("chat_key") or "").strip() or None
            if wechat_chat_key is None:
                conv_id = str(frozen.get("conversation_id") or "").strip()
                if conv_id.startswith("wechat:") and len(conv_id) > len("wechat:"):
                    wechat_chat_key = conv_id[len("wechat:"):].strip() or None
            if wechat_chat_key:
                reply_ctx["chat_key"] = wechat_chat_key
        request = BotInboundRequest(
            text="", channel=channel, sender_id=frozen["sender_id"],
            conversation_id=frozen.get("conversation_id"), message_id=frozen.get("message_id"),
            config_key=config_key, config_path=config_path, bot_config_path=bot_config_path,
            reply_context=reply_ctx)
        if not (config_key or config_path):
            from src.application.bot.control.config_loader import load_bot_config
            from src.application.bot.control.settings import BotSettings, request_with_default_market_scope

            _, cfg = load_bot_config(config_path=bot_config_path, missing_ok=not bool(bot_config_path))
            request = request_with_default_market_scope(request, BotSettings.from_runtime_config(cfg))
        if frozen.get("scope") is None and allow_unscoped:
            # This exception sends only the new live result through its original explicit route.
            def same_path(a, b):
                return (str(Path(a).expanduser().resolve()) if a else None) == (str(Path(b).expanduser().resolve()) if b else None)
            if frozen.get("config_key") != request.config_key or not same_path(frozen.get("config_path"), request.config_path) or not same_path(frozen.get("bot_config_path"), bot_config_path):
                raise ValueError("live reply route changed")
            if channel == "wechat":
                is_analysis_route = str(record.get("reply_route") or "") == "analysis"
                if frozen.get("binding_generation") is not None or is_analysis_route:
                    state_dir_raw = str(transport_identity or "").strip()
                    if not state_dir_raw:
                        raise ValueError("wechat binding identity missing")
                    from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore

                    live_bg = WechatClawbotStateStore(Path(state_dir_raw)).resolve_binding_generation(
                        sender_id=str(frozen.get("sender_id") or ""),
                        group_id=str(payload.get("group_id") or "").strip() or None,
                        chat_key=wechat_chat_key,
                        require_group=bool(payload.get("group_id")),
                        propagate_io_error=True,
                    )
                    if not live_bg or live_bg != frozen.get("binding_generation"):
                        raise ValueError("wechat binding generation changed")
            return
        current = resolve_replay_authorization(request)
        if channel == "wechat" and str(record.get("reply_route") or "") == "analysis":
            if not current.get("binding_generation"):
                raise ValueError("wechat analysis reply requires active binding")
        if not frozen.get("scope") or any(frozen.get(key) != value for key, value in current.items()):
            raise ValueError("reply authority changed")
    except ReplyAuthorizationError:
        raise
    except OSError as exc:
        is_temp = not isinstance(exc, FileNotFoundError)
        raise ReplyAuthorizationError(
            "reply authorization temporarily unavailable" if is_temp else "reply authorization unavailable",
            revoked=not is_temp,
        ) from exc
    except BotConfigScopeError as exc:
        is_temp = _is_temporary_io_error(exc, scope_error_cls=BotConfigScopeError)
        raise ReplyAuthorizationError(
            "reply authorization temporarily unavailable" if is_temp else "reply authorization unavailable",
            revoked=not is_temp,
        ) from exc
    except AgentToolError as exc:
        is_temp = exc.code in _TEMPORARY_CHANNEL_ERROR_CODES or _is_temporary_io_error(
            exc, scope_error_cls=BotConfigScopeError
        )
        raise ReplyAuthorizationError(
            "reply authorization unavailable",
            error_code=exc.code,
            revoked=not is_temp,
        ) from exc
    except (RuntimeError, ValueError, KeyError, TypeError) as exc:
        is_temp = _is_temporary_io_error(exc, scope_error_cls=BotConfigScopeError)
        raise ReplyAuthorizationError("reply authorization unavailable", revoked=not is_temp) from exc


def reply_authorization_predicate(check: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], bool | str]:
    def allowed(record: dict[str, Any]) -> bool | str:
        try:
            check(record)
        except ReplyAuthorizationError as exc:
            return False if exc.revoked else "temporary_unavailable"
        return True
    return allowed
