"""Wire compatibility of the shared continuation protocol."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest

from src.application import query_cursor
from src.application.ledger.api import (
    TradeEventPaginationError,
    decode_evidence_cursor,
    encode_evidence_cursor,
)
from src.infrastructure import signed_cursor


def test_ledger_compatibility_exports_share_the_canonical_codec() -> None:
    assert encode_evidence_cursor is signed_cursor.encode_cursor
    assert decode_evidence_cursor is signed_cursor.decode_cursor
    assert TradeEventPaginationError is signed_cursor.SignedCursorError


def _token(raw: bytes, key: str = "fixture-key") -> str:
    def b64(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")
    return f"{b64(raw)}.{b64(hmac.new(key.encode(), raw, hashlib.sha256).digest())}"


def test_cursor_preserves_wire_bytes_and_expiry_boundary() -> None:
    raw = '{"binding":"账户","exp":1900,"iat":100,"offset":2}'.encode()
    token = encode_evidence_cursor({"binding": "账户", "offset": 2}, " fixture-key ", now=100)
    assert token == _token(raw)
    assert decode_evidence_cursor(token, "fixture-key", now=1899) == json.loads(raw)
    with pytest.raises(TradeEventPaginationError) as exc:
        decode_evidence_cursor(token, "fixture-key", now=1900)
    assert exc.value.code == "cursor_expired"


@pytest.mark.parametrize(("raw", "code"), [
    (b"[]", "invalid_cursor"),
    (b'{"iat":true,"exp":1900}', "invalid_cursor"),
    (b'{"iat":101,"exp":1900}', "invalid_cursor"),
    (b'{"iat":100,"exp":"1900"}', "invalid_cursor"),
])
def test_signed_invalid_state_is_rejected(raw: bytes, code: str) -> None:
    with pytest.raises(TradeEventPaginationError) as exc:
        decode_evidence_cursor(_token(raw), "fixture-key", now=100)
    assert exc.value.code == code


def test_cursor_rejects_wrong_key_and_missing_key() -> None:
    token = encode_evidence_cursor({}, "fixture-key", now=100)
    with pytest.raises(TradeEventPaginationError) as exc:
        decode_evidence_cursor(token, "other-key", now=100)
    assert exc.value.code == "invalid_cursor_signature"
    for operation, value in ((encode_evidence_cursor, {}), (decode_evidence_cursor, token)):
        with pytest.raises(TradeEventPaginationError) as exc:
            operation(value, " ", now=100)
        assert exc.value.code == "cursor_key_unavailable"


def test_query_cursor_defaults_to_wall_clock_and_supports_explicit_now(monkeypatch) -> None:
    monkeypatch.setattr(query_cursor, "_key", lambda: "query-cursor-test-key")
    before = int(time.time())
    default_token = query_cursor.encode_cursor({"binding": "scope", "offset": 1})
    after = int(time.time())
    decoded = query_cursor.decode_evidence_cursor(default_token, query_cursor._key())
    assert before <= decoded["iat"] <= after
    assert decoded["exp"] == decoded["iat"] + signed_cursor.CURSOR_TTL_SECONDS

    issued_at = 1_700_000_000
    token = query_cursor.encode_cursor({"binding": "scope", "offset": 2}, now=issued_at)
    assert query_cursor.decode_cursor(
        token, "scope", now=issued_at + signed_cursor.CURSOR_TTL_SECONDS - 1,
    ) == {
        "binding": "scope",
        "offset": 2,
        "iat": issued_at,
        "exp": issued_at + signed_cursor.CURSOR_TTL_SECONDS,
    }
    with pytest.raises(query_cursor.CursorError, match="cursor_invalidated"):
        query_cursor.decode_cursor(token, "scope", now=issued_at + signed_cursor.CURSOR_TTL_SECONDS)
    with pytest.raises(query_cursor.CursorError, match="cursor_invalidated"):
        query_cursor.decode_cursor(token, "scope", now=issued_at - 1)
    with pytest.raises(signed_cursor.SignedCursorError) as expired_exc:
        signed_cursor.decode_cursor(token, query_cursor._key(), now=issued_at + signed_cursor.CURSOR_TTL_SECONDS)
    assert expired_exc.value.code == "cursor_expired"
    with pytest.raises(signed_cursor.SignedCursorError) as future_exc:
        signed_cursor.decode_cursor(token, query_cursor._key(), now=issued_at - 1)
    assert future_exc.value.code == "invalid_cursor"


def test_query_cursor_now_context_is_deterministic_across_second_boundary_and_validates_types(
    monkeypatch,
) -> None:
    monkeypatch.setattr(query_cursor, "_key", lambda: "query-cursor-test-key")
    fixed_ts = 1_700_000_123

    with query_cursor.query_cursor_now(fixed_ts):
        t0 = int(time.time())
        first = query_cursor.encode_cursor({"binding": "scope", "offset": 3})
        while int(time.time()) == t0:
            time.sleep(0.02)
        second = query_cursor.encode_cursor({"binding": "scope", "offset": 3})
        assert first == second
        assert query_cursor.decode_cursor(first, "scope")["iat"] == fixed_ts
        with query_cursor.query_cursor_now(fixed_ts + 5):
            nested = query_cursor.encode_cursor({"binding": "scope", "offset": 3})
            assert query_cursor.decode_evidence_cursor(
                nested, query_cursor._key(), now=fixed_ts + 5,
            )["iat"] == fixed_ts + 5
        assert query_cursor.decode_cursor(first, "scope")["iat"] == fixed_ts

    # Context restores cleanly after exit and after exception.
    with pytest.raises(RuntimeError, match="boom"):
        with query_cursor.query_cursor_now(fixed_ts):
            raise RuntimeError("boom")
    now_before = int(time.time())
    restored = query_cursor.decode_evidence_cursor(
        query_cursor.encode_cursor({"binding": "scope"}), query_cursor._key(),
    )
    assert restored["iat"] >= now_before

    for invalid in (True, False, 1.5, "100"):
        with pytest.raises(TypeError):
            with query_cursor.query_cursor_now(invalid):  # type: ignore[arg-type]
                pass
        with pytest.raises(TypeError):
            query_cursor.encode_cursor({"binding": "scope"}, now=invalid)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            query_cursor.decode_cursor(None, "scope", now=invalid)  # type: ignore[arg-type]
