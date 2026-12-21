from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Literal

from src.application.analysis_routing import classify_sensitive_routing

ChatKind = Literal["private", "group", "unknown"]
MessageOrigin = Literal["direct_text", "other", "unknown"]


_WECHAT_PRIVATE_MARKERS = frozenset({"private", "p2p", "direct", "single", "c2c", "dm", "1"})
_WECHAT_GROUP_MARKERS = frozenset({"group", "room", "chatroom", "2"})
_WECHAT_NON_DIRECT_KEYS = frozenset(
    {
        "quote",
        "quoted",
        "quote_msg",
        "quoted_message",
        "ref_msg",
        "refer_msg",
        "reply_to",
        "forward",
        "forwarded",
        "history",
        "card",
        "card_item",
        "image_item",
        "file_item",
        "voice_item",
        "video_item",
        "mentions",
        "at_list",
    }
)
_WECHAT_AT_RE = re.compile(r"<at\b", flags=re.IGNORECASE)


@dataclass(frozen=True)
class WechatMessageProvenance:
    chat_kind: ChatKind
    origin: MessageOrigin
    native_text: str | None
    native_message_id: str | None
    normalized_text: str = ""


def response_code(response: dict[str, Any]) -> int | None:
    for key in ("ret", "errcode", "code"):
        value = response.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value)
    return None


def response_success(response: dict[str, Any]) -> bool:
    if response == {}:
        return True
    if response.get("ok") is True:
        return True
    return response_code(response) == 0


def response_message_id(response: dict[str, Any]) -> str | None:
    for key in ("message_id", "messageId", "id", "client_msg_id"):
        value = response.get(key)
        if value:
            return str(value)
    data = response.get("data")
    if isinstance(data, dict):
        return response_message_id(data)
    result = response.get("result")
    if isinstance(result, dict):
        return response_message_id(result)
    return None


def extract_first_string(payload: dict[str, Any], keys: tuple[str, ...]) -> str:
    for item in _walk_dicts(payload):
        for key in keys:
            value = item.get(key)
            if value is None or isinstance(value, (bool, dict, list, tuple, set)):
                continue
            text = str(value).strip()
            if text:
                return text
    return ""


def extract_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract inbound messages ONLY from trusted top-level update containers (never nested history/quote/forward)."""
    if not isinstance(payload, dict):
        return []
    containers: list[dict[str, Any]] = [payload]
    for wrapper_key in ("data", "result"):
        wrapped = payload.get(wrapper_key)
        if isinstance(wrapped, dict):
            containers.append(wrapped)

    messages: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for container in containers:
        for key in ("message_list", "messages", "updates", "msgs", "item_list", "items"):
            raw = container.get(key)
            if isinstance(raw, list):
                for entry in raw:
                    if isinstance(entry, dict):
                        if key == "item_list" and not (message_context_token(entry) and message_user_id(entry)):
                            continue
                        if id(entry) not in seen_ids:
                            seen_ids.add(id(entry))
                            messages.append(entry)
    if not messages:
        for container in containers:
            if _has_non_direct_fields(container):
                continue
            if message_context_token(container) and message_user_id(container):
                if id(container) not in seen_ids:
                    seen_ids.add(id(container))
                    messages.append(container)
    return messages


def _top_level_first_string(message: dict[str, Any], keys: tuple[str, ...]) -> str:
    """Read current-message metadata without borrowing fields from nested content."""
    for key in keys:
        value = message.get(key)
        if value is None or isinstance(value, (bool, dict, list, tuple, set)):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def message_context_token(message: dict[str, Any]) -> str:
    return _top_level_first_string(message, ("context_token", "contextToken", "reply_context_token"))


def message_user_id(message: dict[str, Any]) -> str:
    for key in ("from_user_id", "fromUserId", "user_id", "userId", "sender_id", "senderId"):
        value = message.get(key)
        if value is None or isinstance(value, (bool, dict, list, tuple, set)):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def message_group_id(message: dict[str, Any]) -> str:
    return _top_level_first_string(message, ("group_id", "groupId", "room_id", "roomId"))


def message_chat_key(message: dict[str, Any]) -> str:
    return (
        _top_level_first_string(message, ("chat_key", "chatKey", "conversation_id", "conversationId"))
        or message_group_id(message)
        or message_user_id(message)
    )


def message_id(message: dict[str, Any]) -> str:
    return _top_level_first_string(message, ("message_id", "messageId", "msg_id", "msgId", "id"))


def message_text(message: dict[str, Any]) -> str:
    _, _, normalized = _parse_wechat_message_text(message)
    return normalized


def _walk_dicts(value: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(value, dict):
        out.append(value)
        for child in value.values():
            out.extend(_walk_dicts(child))
    elif isinstance(value, list):
        for child in value:
            out.extend(_walk_dicts(child))
    return out


_WECHAT_EXPLICIT_CHAT_KEYS = ("chat_key", "chatKey", "conversation_id", "conversationId")


def _strict_native_str(value: Any) -> str | None:
    if isinstance(value, str) and value and value == value.strip():
        return value
    return None


def _top_level_native_str(message: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    """Strictly extract a native non-empty str value; reject bool/int/dict/list/whitespace padding."""
    for key in keys:
        if key not in message or message.get(key) is None:
            continue
        value = message.get(key)
        if not isinstance(value, str):
            return None
        return _strict_native_str(value)
    return None


def _has_valid_explicit_chat_key(message: dict[str, Any]) -> bool:
    """Validate explicit chat_key/conversation_id fields while preserving the omitted/None default protocol."""
    top_value: str | None = None
    for key in _WECHAT_EXPLICIT_CHAT_KEYS:
        if key in message and message.get(key) is not None:
            strict = _strict_native_str(message.get(key))
            if strict is None:
                return False
            if top_value is None:
                top_value = strict
            elif strict != top_value:
                return False
    if top_value is None:
        for node in _walk_dicts(message)[1:]:
            for key in _WECHAT_EXPLICIT_CHAT_KEYS:
                if key in node and node.get(key) is not None:
                    return False
    return True


def _top_level_group_or_private_flag(message: dict[str, Any]) -> ChatKind:
    signals: set[ChatKind] = set()
    if message_group_id(message):
        signals.add("group")
    if "is_group" in message and message.get("is_group") is not None:
        raw_is_group = message.get("is_group")
        if raw_is_group is True:
            signals.add("group")
        elif raw_is_group is False:
            signals.add("private")
        else:
            signals.add("unknown")
    if "is_private" in message and message.get("is_private") is not None:
        raw_is_private = message.get("is_private")
        if raw_is_private is True:
            signals.add("private")
        elif raw_is_private is False:
            signals.add("group")
        else:
            signals.add("unknown")
    for key in ("chat_type", "chatType", "session_type", "sessionType", "scene"):
        if key not in message or message.get(key) is None:
            continue
        raw = message.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (str, int)):
            signals.add("unknown")
            continue
        marker = str(raw).strip().lower()
        if not marker:
            continue
        if marker in _WECHAT_GROUP_MARKERS:
            signals.add("group")
        elif marker in _WECHAT_PRIVATE_MARKERS:
            signals.add("private")
        else:
            signals.add("unknown")
    if signals == {"private"}:
        return "private"
    if signals == {"group"}:
        return "group"
    # Conflicting flags, unrecognized markers, or absence of group_id NEVER prove private chat.
    return "unknown"


def _has_non_direct_fields(mapping: dict[str, Any]) -> bool:
    for key in _WECHAT_NON_DIRECT_KEYS:
        value = mapping.get(key)
        if value not in (None, "", False, [], {}):
            return True
    return False


_ALLOWED_DIRECT_ITEM_KEYS = frozenset({"type", "text_item", "id", "item_id", "seq"})


def _collect_text_paths(
    value: Any,
    *,
    path: tuple[str | int, ...] = (),
    out: list[tuple[tuple[str | int, ...], Any]] | None = None,
) -> list[tuple[tuple[str | int, ...], Any]]:
    if out is None:
        out = []
    if isinstance(value, dict):
        for key, child in value.items():
            key_str = str(key)
            if key_str in ("text", "content") and child not in (None, ""):
                out.append((path + (key_str,), child))
            if isinstance(child, (dict, list)):
                _collect_text_paths(child, path=path + (key_str,), out=out)
    elif isinstance(value, list):
        for idx, child in enumerate(value):
            if isinstance(child, (dict, list)):
                _collect_text_paths(child, path=path + (idx,), out=out)
    return out


def _extract_canonical_text(message: dict[str, Any]) -> str:
    """Extract normalized text ONLY from trusted canonical WeChat message containers, never side branches."""
    for list_key in ("item_list", "items"):
        raw_items = message.get(list_key)
        if isinstance(raw_items, list):
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                text_item = item.get("text_item")
                if isinstance(text_item, dict):
                    val = text_item.get("text")
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    top_text_item = message.get("text_item")
    if isinstance(top_text_item, dict):
        val = top_text_item.get("text")
        if isinstance(val, str) and val.strip():
            return val.strip()
    for top_key in ("text", "content"):
        val = message.get(top_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for list_key in ("item_list", "items"):
        raw_items = message.get(list_key)
        if isinstance(raw_items, list):
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                for key in ("text", "content"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    return ""


def _parse_wechat_message_text(message: dict[str, Any]) -> tuple[MessageOrigin, str | None, str]:
    """Single-pass extraction producing provenance, verbatim native text, and canonical normalized text."""
    if not isinstance(message, dict):
        return "unknown", None, ""

    normalized_text = _extract_canonical_text(message)

    # Any non-direct field anywhere in the message disqualifies direct_text.
    for node in _walk_dicts(message):
        if _has_non_direct_fields(node):
            return "other", None, normalized_text

    # Reject mixed/multi-source text containers (e.g. top-level text/content alongside item_list/items/text_item).
    present_text_sources = 0
    for top_key in ("text", "content"):
        val = message.get(top_key)
        if val not in (None, ""):
            present_text_sources += 1
    for struct_key in ("item_list", "items", "text_item"):
        if struct_key in message and message.get(struct_key) is not None:
            present_text_sources += 1
    if present_text_sources > 1:
        return "other", None, normalized_text

    list_key = None
    for candidate in ("item_list", "items"):
        if candidate in message and message.get(candidate) is not None:
            list_key = candidate
            break

    raw_text: str | None = None
    native_path: tuple[str | int, ...] | None = None
    if list_key is not None:
        raw_items = message.get(list_key)
        if not isinstance(raw_items, list) or len(raw_items) != 1:
            return "other", None, normalized_text
        item = raw_items[0]
        if not isinstance(item, dict) or _has_non_direct_fields(item):
            return "other", None, normalized_text
        if not set(item.keys()).issubset(_ALLOWED_DIRECT_ITEM_KEYS):
            return "other", None, normalized_text
        item_type = item.get("type")
        if item_type is not None:
            if isinstance(item_type, bool) or str(item_type).strip().lower() not in {"1", "text"}:
                return "other", None, normalized_text
        text_item = item.get("text_item")
        if not isinstance(text_item, dict) or _has_non_direct_fields(text_item):
            return "other", None, normalized_text
        if set(text_item.keys()) != {"text"}:
            return "other", None, normalized_text
        value = text_item.get("text")
        if not isinstance(value, str) or not value:
            return "unknown", None, normalized_text
        raw_text = value
        native_path = (list_key, 0, "text_item", "text")
    elif isinstance(message.get("text_item"), dict):
        text_item = message["text_item"]
        if _has_non_direct_fields(text_item) or set(text_item.keys()) != {"text"}:
            return "other", None, normalized_text
        value = text_item.get("text")
        if not isinstance(value, str) or not value:
            return "unknown", None, normalized_text
        raw_text = value
        native_path = ("text_item", "text")
    else:
        return "unknown", None, normalized_text

    # Any stray nested text/content branch (e.g. metadata.text) makes the message mixed-source -> never direct_text.
    all_text_paths = _collect_text_paths(message)
    if any(path != native_path for path, _ in all_text_paths):
        return "other", None, normalized_text

    if _WECHAT_AT_RE.search(raw_text):
        return "other", raw_text, raw_text.strip()
    return "direct_text", raw_text, raw_text.strip()


def _extract_unique_native_text(message: dict[str, Any]) -> tuple[MessageOrigin, str | None]:
    origin, native_text, _ = _parse_wechat_message_text(message)
    return origin, native_text


def wechat_message_provenance(
    message: dict[str, Any],
    *,
    matched_binding: dict[str, Any] | None = None,
    require_binding: bool = False,
) -> WechatMessageProvenance:
    """Verify private-chat flag, unique text item, native message ID, sender, and binding."""
    if not isinstance(message, dict):
        return WechatMessageProvenance("unknown", "unknown", None, None, "")

    sender_id = _top_level_native_str(
        message,
        ("from_user_id", "fromUserId", "user_id", "userId", "sender_id", "senderId"),
    ) or ""
    native_msg_id = _top_level_native_str(message, ("message_id", "messageId", "msg_id", "msgId", "id"))
    top_context_token = _top_level_native_str(message, ("context_token", "contextToken", "reply_context_token")) or ""

    chat_kind = _top_level_group_or_private_flag(message)
    if chat_kind == "private":
        if not sender_id or not top_context_token or not _has_valid_explicit_chat_key(message):
            chat_kind = "unknown"
        elif require_binding:
            if not isinstance(matched_binding, dict):
                chat_kind = "unknown"
            elif str(matched_binding.get("to_user_id") or "").strip() != sender_id:
                chat_kind = "unknown"
            elif str(matched_binding.get("group_id") or "").strip():
                chat_kind = "unknown"

    origin, native_text, normalized_text = _parse_wechat_message_text(message)
    if origin == "direct_text" and not native_msg_id:
        origin = "unknown"

    return WechatMessageProvenance(
        chat_kind=chat_kind,
        origin=origin,
        native_text=native_text,
        native_message_id=native_msg_id,
        normalized_text=normalized_text,
    )


def is_sensitive_wechat_event(message: dict[str, Any]) -> bool:
    """Conservative check before writing WeChat bindings: anything not proven ordinary text is sensitive."""
    if not isinstance(message, dict):
        return True
    provenance = wechat_message_provenance(message)
    if provenance.origin != "direct_text":
        return True
    sensitivity = classify_sensitive_routing(
        text=provenance.normalized_text,
        native_text=provenance.native_text,
        raw_payload=message,
    )
    return sensitivity != "none"
