"""Pure Feishu message payload, request-budget, and fallback classification helpers.

This leaf module has zero dependency on ``src.application`` or ``lark_oapi`` so
offline rendering and budget validation keep working even when the built-in
``feishu`` transport capability is absent or unloaded.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from src.infrastructure.feishu_bitable import FeishuPermanentError


HttpJsonFn = Callable[..., dict[str, Any]]

FEISHU_REPLY_REQUEST_BUDGET_BYTES = 28 * 1024
FEISHU_REPLY_TOO_LARGE = "FEISHU_REPLY_TOO_LARGE"
_FEISHU_REPLY_MESSAGE_TYPES = {"text", "post", "interactive"}
FEISHU_SEND_REQUEST_BUDGET_BYTES = 28 * 1024
FEISHU_SEND_TOO_LARGE = "FEISHU_SEND_TOO_LARGE"
_FEISHU_SEND_MESSAGE_TYPES = {"text", "post", "interactive"}
FEISHU_PATCH_REQUEST_BUDGET_BYTES = 28 * 1024
FEISHU_PATCH_TOO_LARGE = "FEISHU_PATCH_TOO_LARGE"
FEISHU_POST_REQUEST_BUDGET_BYTES = 28 * 1024
FEISHU_POST_TOO_LARGE = "FEISHU_POST_TOO_LARGE"
_POST_BLANK_PARAGRAPH = [{"tag": "text", "text": "\u00a0"}]


def permanent_failure_allows_fallback(exc: FeishuPermanentError, *, too_large_code: str) -> bool:
    """Report whether a permanent Feishu failure can be retried with a smaller payload.

    ``too_large_code`` is the ``local_error_code`` the calling operation raises when
    its payload exceeded the request budget (``FEISHU_REPLY_TOO_LARGE`` for replies,
    ``FEISHU_SEND_TOO_LARGE`` for sends); any other permanent failure counts only
    when it carries an explicit API code or a non-408 4xx HTTP status (excluding
    booleans and HTTP 408 Request Timeout, whose delivery outcome is unknown).
    """
    response = exc.response if isinstance(exc.response, dict) else {}
    if str(response.get("local_error_code") or "") == too_large_code:
        return True
    http_status = response.get("http_status")
    return exc.code is not None or (
        isinstance(http_status, int)
        and not isinstance(http_status, bool)
        and 400 <= http_status <= 499
        and http_status != 408
    )


def _post_md_paragraphs(markdown: str) -> list[list[dict[str, str]]]:
    """Split canonical Markdown into Feishu post paragraphs.

    Feishu collapses empty lines inside a single md node, while placeholder
    spacer characters (for example the zero-width space the daily brief uses
    as a visible blank line) leak into rendered lines on desktop and break
    line-start ``**bold**`` markers. Keep those placeholders out of md nodes
    and map each separator to a dedicated plain-text spacer paragraph.
    """

    paragraphs: list[list[dict[str, str]]] = []
    current: list[str] = []

    def _flush_current() -> None:
        nonlocal current
        if current:
            paragraphs.append([{"tag": "md", "text": "\n".join(current)}])
            current = []

    for line in markdown.split("\n"):
        if not line.strip(" \t\u200b"):
            _flush_current()
            if paragraphs and paragraphs[-1] != _POST_BLANK_PARAGRAPH:
                paragraphs.append([{"tag": "text", "text": "\u00a0"}])
            continue
        current.append(line)
    _flush_current()
    if paragraphs and paragraphs[-1] == _POST_BLANK_PARAGRAPH:
        paragraphs.pop()
    if not paragraphs:
        paragraphs.append([{"tag": "md", "text": markdown}])
    return paragraphs


def build_message_payload(
    *, open_id: str, msg_type: str, content: dict[str, Any], uuid: str | None = None,
) -> dict[str, Any]:
    """Canonical send body shared by preparation budgeting and the actual sender."""
    payload = {
        "receive_id": str(open_id or "").strip(),
        "msg_type": msg_type,
        "content": json.dumps(content, ensure_ascii=False),
    }
    if uuid:
        payload["uuid"] = str(uuid)
    return payload


def build_post_message_payload(*, open_id: str, markdown: str, uuid: str | None = None) -> dict[str, Any]:
    """Canonical post body shared by preparation budgeting and the actual sender."""
    payload = {
        "receive_id": str(open_id or "").strip(),
        "msg_type": "post",
        "content": json.dumps(
            {
                "zh_cn": {
                    "content": _post_md_paragraphs(str(markdown or "").strip()),
                }
            },
            ensure_ascii=False,
        ),
    }
    if uuid:
        payload["uuid"] = str(uuid)

    return payload


def feishu_request_body_bytes(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
