"""Signed query continuation primitives shared by capability and display adapters."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import hmac
import json
from typing import Any

from src.infrastructure.signed_cursor import (
    decode_cursor as decode_evidence_cursor,
    encode_cursor as encode_evidence_cursor,
)
from src.application.secret_store import INBOUND_OPERATION_HMAC_KEY, SecretError, resolve_secret

_CURSOR_NOW_SECONDS: ContextVar[int | None] = ContextVar(
    "query_cursor_now_seconds",
    default=None,
)


class CursorError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _resolve_now(now: int | None) -> int | None:
    if now is None:
        return _CURSOR_NOW_SECONDS.get()
    if isinstance(now, bool) or not isinstance(now, int):
        raise TypeError("cursor now must be an int epoch second")
    return now


@contextmanager
def query_cursor_now(now: int):
    if isinstance(now, bool) or not isinstance(now, int):
        raise TypeError("cursor now must be an int epoch second")
    token = _CURSOR_NOW_SECONDS.set(now)
    try:
        yield
    finally:
        _CURSOR_NOW_SECONDS.reset(token)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _key() -> str:
    try:
        secret = resolve_secret(INBOUND_OPERATION_HMAC_KEY)
    except SecretError:
        raise CursorError("continuation_unavailable") from None
    if not secret:
        raise CursorError("continuation_unavailable")
    return hmac.new(secret.encode(), b"options-monitor/project-files/v1", hashlib.sha256).hexdigest()


def decode_cursor(
    cursor: str | None,
    binding: str,
    *,
    now: int | None = None,
) -> dict[str, Any] | None:
    resolved_now = _resolve_now(now)
    if not cursor:
        return None
    if not isinstance(cursor, str) or len(cursor) > 8192:
        raise CursorError("cursor_invalidated")
    try:
        state = decode_evidence_cursor(cursor, _key(), now=resolved_now)
    except CursorError:
        raise
    except ValueError:
        raise CursorError("cursor_invalidated") from None
    if state.get("binding") != binding:
        raise CursorError("cursor_invalidated")
    return state


def encode_cursor(
    state: dict[str, Any],
    *,
    now: int | None = None,
) -> str:
    cursor = encode_evidence_cursor(state, _key(), now=_resolve_now(now))
    if len(cursor) > 8192:
        raise CursorError("scope_too_broad")
    return cursor
