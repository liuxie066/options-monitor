"""Model-free trusted analysis routing, strict /prompt & cancellation syntax, and sensitive text classification."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Any, Literal


# Q3 approved fixed customer-facing copy (exact strings).
UNKNOWN_PRIVATE_HELP_TEXT = "用 /positions 查持仓，/status 查状态，/help 看更多命令。/prompt 尚未开放。"
PROMPT_NOT_OPEN_TEXT = "外部 Agent 分析尚未开放，本次未执行。"

REDACTED_ANALYSIS_PROMPT = "[redacted:analysis_prompt]"
REDACTED_ANALYSIS_CONTROL = "[redacted:analysis_control]"
REDACTED_PLACEHOLDERS = frozenset({REDACTED_ANALYSIS_PROMPT, REDACTED_ANALYSIS_CONTROL})

ANALYSIS_REPLY_ROUTE = "analysis"
DETERMINISTIC_REPLY_ROUTE = "deterministic"

SensitivityKind = Literal["none", "analysis_prompt", "analysis_control"]
PromptMatchKind = Literal["none", "prompt_question", "prompt_bare", "prompt_variant"]

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_AT_TAG_RE = re.compile(r"<at\b[^>]*>.*?</at>", flags=re.IGNORECASE | re.DOTALL)
_STRICT_REPLACEMENT_RE = re.compile(r"取消当前分析[，,][ \t]*改为[：:]?[ \t]*([^\r\n]+)")
_CONSERVATIVE_CONTROL_RE = re.compile(r"(?:取消分析|停止分析|取消当前分析)")
_CONSERVATIVE_PROMPT_RE = re.compile(r"/prompt\b|/prompt", flags=re.IGNORECASE)


@dataclass(frozen=True)
class PromptParseResult:
    kind: PromptMatchKind
    question: str | None = None


def sha256_utf8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_valid_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.fullmatch(value))


def analysis_control_replacement(text: str | None) -> str | None:
    """Only complete, unquoted, unprefixed analysis-control utterances have authority."""
    if not isinstance(text, str) or not text:
        return None
    if text in {"取消分析", "停止分析"}:
        return ""
    match = _STRICT_REPLACEMENT_RE.fullmatch(text)
    if not match:
        return None
    replacement = match.group(1)
    if not _strip_zero_width_and_space(replacement):
        return None
    return replacement


def parse_strict_prompt(raw_text: str | None) -> PromptParseResult:
    """Strictly parse `/prompt` from an already authenticated native text or replacement segment.

    Rules (design v2 §2.2 #4):
    - Exact ASCII lowercase `/prompt` starting at index 0.
    - Followed by one or more ASCII spaces or tabs and non-empty content -> prompt_question.
    - Bare `/prompt` (or `/prompt` followed only by spaces/tabs/zero-width) -> prompt_bare.
    - Misspellings (`/promptx`), uppercase (`/PROMPT`), leading spaces/@/quote, zero-width
      separators (`/prompt\\u200b...`), or hits only after cleaning -> prompt_variant
      (must never start analysis and must never fall through to extract inner commands).
    """
    if not isinstance(raw_text, str) or not raw_text:
        return PromptParseResult("none")

    if raw_text == "/prompt":
        return PromptParseResult("prompt_bare")

    if raw_text.startswith("/prompt"):
        rest = raw_text[7:]
        if rest and rest[0] in (" ", "\t"):
            question = rest.lstrip(" \t")
            if not _strip_zero_width_and_space(question):
                return PromptParseResult("prompt_bare")
            return PromptParseResult("prompt_question", question=question)
        return PromptParseResult("prompt_variant")

    cleaned = _clean_for_conservative_check(raw_text)
    if cleaned.lower().startswith("/prompt"):
        return PromptParseResult("prompt_variant")

    return PromptParseResult("none")


def classify_sensitive_text(text: str | None) -> SensitivityKind:
    """Conservatively classify whether a text cannot be excluded from carrying analysis or control content.

    Checks raw text BEFORE removing <at> tags so sensitive content hidden inside <at>...</at>
    is never missed, and preserves outer /prompt semantics when a prompt body mentions cancel words.
    """
    if not isinstance(text, str) or not text:
        return "none"
    if text in REDACTED_PLACEHOLDERS:
        return "analysis_control" if text == REDACTED_ANALYSIS_CONTROL else "analysis_prompt"
    if analysis_control_replacement(text) is not None:
        return "analysis_control"
    if parse_strict_prompt(text).kind in {"prompt_question", "prompt_bare"}:
        return "analysis_prompt"
    raw_no_zw = _ZERO_WIDTH_RE.sub("", text).strip()
    cleaned = _clean_for_conservative_check(text)
    if raw_no_zw.lower().startswith("/prompt") or cleaned.lower().startswith("/prompt"):
        return "analysis_prompt"
    for candidate in (raw_no_zw, cleaned):
        if not candidate:
            continue
        if _CONSERVATIVE_CONTROL_RE.search(candidate):
            return "analysis_control"
        if _CONSERVATIVE_PROMPT_RE.search(candidate):
            return "analysis_prompt"
    return "none"


def classify_sensitive_routing(
    *,
    text: str | None = None,
    native_text: str | None = None,
    raw_payload: Any = None,
) -> SensitivityKind:
    """Conservatively classify an inbound event before writing bindings, audit rows, or claims."""
    for candidate in (native_text, text):
        kind = classify_sensitive_text(candidate)
        if kind != "none":
            return kind
    if raw_payload is not None:
        for candidate in _iter_strings(raw_payload):
            kind = classify_sensitive_text(candidate)
            if kind != "none":
                return kind
    return "none"


def redacted_placeholder_for(sensitivity: SensitivityKind) -> str:
    if sensitivity == "analysis_control":
        return REDACTED_ANALYSIS_CONTROL
    return REDACTED_ANALYSIS_PROMPT


def is_sensitive_audit_row(*, raw_text: Any = None, decision: Any = None) -> bool:
    raw = str(raw_text or "")
    if raw in REDACTED_PLACEHOLDERS:
        return True
    dec = str(decision or "").strip()
    return dec in {
        "analysis_prompt",
        "analysis_prompt_failed",
        "analysis_prompt_not_open",
        "analysis_cancelled",
        "analysis_control",
        "analysis_help",
        "analysis_denied",
        "analysis_ignored",
    }


def sanitize_sensitive_reply_receipt(receipt: Any) -> dict[str, Any]:
    """Keep only fixed metadata and delivery IDs in a sensitive audit row's reply receipt."""
    if not isinstance(receipt, dict):
        return {}
    allowed_top = (
        "schema_version",
        "attempted",
        "ok",
        "reason",
        "channel",
        "provider",
        "message_id",
        "outbound_message_id",
        "delivery_confirmed",
        "error_code",
        "provider_response_code",
    )
    out = {key: receipt[key] for key in allowed_top if key in receipt and receipt[key] is not None}
    render = receipt.get("render")
    if isinstance(render, dict):
        allowed_render = (
            "mode",
            "renderer_version",
            "card_schema",
            "request_body_bytes",
            "source_sha256",
            "rendered_sha256",
            "markdown_table_detected",
            "truncated",
            "fallback_used",
        )
        sanitized_render = {
            key: render[key]
            for key in allowed_render
            if key in render and render[key] is not None
        }
        if sanitized_render:
            out["render"] = sanitized_render
    return out


def sanitize_sensitive_control_payload(control: Any) -> dict[str, Any] | None:
    """Keep only minimal approval metadata for sensitive control rows; never persist query answers or payloads."""
    if not isinstance(control, dict):
        return None
    action_kind = str(control.get("action_kind") or "").strip()
    requires_confirmation = bool(control.get("requires_confirmation"))
    if action_kind != "operation" and not requires_confirmation:
        return None
    allowed = (
        "status",
        "intent_name",
        "safety_class",
        "action_kind",
        "reason",
        "tool_name",
        "executed",
        "ok",
        "requires_confirmation",
    )
    sanitized = {key: control[key] for key in allowed if key in control and control[key] is not None}
    return sanitized or None


def _sanitize_sensitive_decision(decision: Any) -> dict[str, Any] | None:
    if not isinstance(decision, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("allowed", "reason", "tool_name", "risk_level", "source"):
        if key in decision and decision[key] is not None:
            out[key] = decision[key]
    sender = decision.get("sender")
    if isinstance(sender, dict):
        safe_sender = {
            key: sender[key]
            for key in ("allowed", "reason", "matched_entry")
            if key in sender and sender[key] is not None
        }
        if safe_sender:
            out["sender"] = safe_sender
    return out or None


def _sanitize_sensitive_analysis_control(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("status", "target_run_id"):
        if key in value:
            out[key] = value[key]
    for list_key in ("target_run_ids", "cancelled_run_ids"):
        raw = value.get(list_key)
        if isinstance(raw, list):
            out[list_key] = [str(item) for item in raw if item is not None]
    return out or None


def sanitize_sensitive_audit_response(response: Any) -> dict[str, Any]:
    """Ensure persisted audit responses for sensitive routes never retain question/answer plaintext."""
    if not isinstance(response, dict):
        return {}
    data_raw = response.get("data")
    data = dict(data_raw) if isinstance(data_raw, dict) else {}
    safe_data: dict[str, Any] = {}
    for key in ("command_id", "status"):
        if key in data and isinstance(data[key], (str, int, float, bool)):
            safe_data[key] = data[key]
    safe_ac = _sanitize_sensitive_analysis_control(data.get("analysis_control"))
    if safe_ac is not None:
        safe_data["analysis_control"] = safe_ac
    safe_dec = _sanitize_sensitive_decision(data.get("decision"))
    if safe_dec is not None:
        safe_data["decision"] = safe_dec
    if isinstance(data.get("operation_id"), str) and data["operation_id"]:
        for key in ("operation_id", "operation_type", "operation_status", "requires_confirmation"):
            if key in data and isinstance(data[key], (str, bool)):
                safe_data[key] = data[key]
    req = data.get("request")
    if isinstance(req, dict):
        safe_data["request"] = {
            k: req.get(k)
            for k in (
                "schema_version",
                "channel",
                "sender_id",
                "message_id",
                "conversation_id",
                "config_key",
                "config_path",
            )
            if k in req
        }
    resp_text = data.get("response_text")
    if isinstance(resp_text, str) and resp_text in _SAFE_FIXED_RESPONSE_TEXTS:
        safe_data["response_text"] = resp_text
    if isinstance(data.get("reply"), dict):
        safe_data["reply"] = sanitize_sensitive_reply_receipt(data["reply"])

    error_raw = response.get("error")
    safe_error: dict[str, Any] | None = None
    if isinstance(error_raw, dict):
        safe_error = {
            key: error_raw[key]
            for key in ("code",)
            if key in error_raw and error_raw[key] is not None
        }
        if not safe_error:
            safe_error = None

    meta_raw = response.get("meta")
    meta = dict(meta_raw) if isinstance(meta_raw, dict) else {}
    safe_meta: dict[str, Any] = {}
    for key in ("audit_db", "idempotent_replay", "original_command_id", "reply_route", "sensitivity"):
        if key in meta:
            safe_meta[key] = meta[key]
    bot_meta = meta.get("bot")
    if isinstance(bot_meta, dict):
        safe_bot_meta: dict[str, Any] = {}
        for key in ("enabled", "route", "decision"):
            if key in bot_meta:
                safe_bot_meta[key] = bot_meta[key]
        if safe_bot_meta:
            safe_meta["bot"] = safe_bot_meta

    out: dict[str, Any] = {
        "schema_version": response.get("schema_version") or "1.0",
        "tool_name": str(response.get("tool_name") or "bot.handle"),
        "ok": bool(response.get("ok", False)),
        "data": safe_data,
        "meta": safe_meta,
    }
    if safe_error is not None:
        out["error"] = safe_error
    return out


_SAFE_FIXED_RESPONSE_TEXTS = frozenset(
    {
        "",
        UNKNOWN_PRIVATE_HELP_TEXT,
        PROMPT_NOT_OPEN_TEXT,
        "已请求取消当前分析；迟到结果不会作为新回答提交。",
        "该分析已完成，已提交的回复不会撤回。",
        "当前没有正在运行的分析。",
        "原消息已经处理，本次未再次取消或替换。",
        "当前分析作用域不可用，本次未取消或替换。",
        "原消息处理中，本次未再次执行，可稍后查询同一消息。",
        "原消息业务结果未确认；本次未再次执行。请按 command_id 核查已有操作记录、工具读回和送达回执；未知时勿重新执行。",
        "原消息未进入业务执行，但结果未保存完成；本次未再次执行，请先核查 command_id。",
        "原消息的作用域无法验证；请发送新消息。",
        "请求等待或准备已超过总时间预算，本次未完成。请重新发起请求。",
    }
)


def _strip_zero_width_and_space(text: str) -> str:
    return _ZERO_WIDTH_RE.sub("", text).strip()


def _clean_for_conservative_check(text: str) -> str:
    cleaned = _AT_TAG_RE.sub(" ", text)
    cleaned = _ZERO_WIDTH_RE.sub("", cleaned)
    cleaned = cleaned.strip()
    while cleaned and cleaned[0] in ">＞\"'‘’“”`":
        cleaned = cleaned[1:].strip()
    return cleaned


def _iter_strings(value: Any, *, _depth: int = 0) -> list[str]:
    if _depth > 16:
        return []
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            out.extend(_iter_strings(v, _depth=_depth + 1))
    elif isinstance(value, (list, tuple)):
        for v in value:
            out.extend(_iter_strings(v, _depth=_depth + 1))
    return out


__all__ = [
    "ANALYSIS_REPLY_ROUTE",
    "DETERMINISTIC_REPLY_ROUTE",
    "PROMPT_NOT_OPEN_TEXT",
    "PromptMatchKind",
    "PromptParseResult",
    "REDACTED_ANALYSIS_CONTROL",
    "REDACTED_ANALYSIS_PROMPT",
    "REDACTED_PLACEHOLDERS",
    "SensitivityKind",
    "UNKNOWN_PRIVATE_HELP_TEXT",
    "analysis_control_replacement",
    "classify_sensitive_routing",
    "classify_sensitive_text",
    "is_sensitive_audit_row",
    "is_valid_sha256_hex",
    "parse_strict_prompt",
    "redacted_placeholder_for",
    "sanitize_sensitive_audit_response",
    "sanitize_sensitive_control_payload",
    "sanitize_sensitive_reply_receipt",
    "sha256_utf8",
]
