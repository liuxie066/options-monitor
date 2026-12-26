"""Unit tests for src/infrastructure/feishu_bitable.py.

Focus:
- retry behavior for transient/rate limit
- token cache refresh behavior
- error classification from HTTPError with JSON body

We avoid importing the whole app; only the module under test.
"""

from __future__ import annotations

import json
import threading
from unittest.mock import patch

import pytest


@pytest.mark.parametrize("operation", ["search", "list"])
@pytest.mark.parametrize("failure", ["missing_cursor", "page_limit", "missing_has_more", "missing_items"])
def test_record_reads_reject_incomplete_pagination(monkeypatch, operation: str, failure: str) -> None:
    from src.infrastructure import feishu_bitable as fb

    calls = 0
    def fake_http_json(_method, _url, payload=None, **_kwargs):
        nonlocal calls
        calls += 1
        if failure == "missing_items" and calls > 1:
            return {"code": 0, "data": {"items": [{"record_id": "later"}], "has_more": False}}
        data = {
            "items": [{"record_id": "partial"}],
            "has_more": True,
            "page_token": None if failure == "missing_cursor" else "next",
        }
        if failure == "missing_has_more":
            data.pop("has_more")
        if failure == "missing_items":
            data.pop("items")
        return {"code": 0, "data": data}

    monkeypatch.setattr(fb, "http_json", fake_http_json)
    read = fb.bitable_search_records if operation == "search" else fb.bitable_list_records
    with pytest.raises(fb.FeishuPermanentError, match="pagination incomplete"):
        read("token", "app", "table", max_pages=1 if failure == "page_limit" else 2)


def _make_http_error(status: int, body: str | bytes | None):
    import urllib.error

    class FakeHTTPError(urllib.error.HTTPError):
        def __init__(self):
            self.code = status
            self.msg = ""
            self.hdrs = {}
            self.filename = None
            self._body = body

        def read(self):
            return self._body if isinstance(self._body, (bytes, type(None))) else self._body.encode("utf-8")

    return FakeHTTPError()


def _token_body(token: str) -> bytes:
    return json.dumps({"code": 0, "tenant_access_token": token, "expire": 7200}).encode("utf-8")


class _FakeResp:
    """Minimal stand-in for the response object feishu_bitable reads."""

    def __init__(self, body: bytes = _token_body("token-app_a")):
        self._body = body
        self.status = 200

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_http_json_retries_on_429_then_succeeds() -> None:
    from src.infrastructure import feishu_bitable as fb

    ok_body = json.dumps({"code": 0, "msg": "ok", "data": {"x": 1}}).encode("utf-8")
    err_body = json.dumps({"code": 99991400, "msg": "rate limit"})
    fake_429 = _make_http_error(429, err_body)

    calls = {"n": 0}

    def side_effect(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise fake_429
        return _FakeResp(ok_body)

    with patch("urllib.request.build_opener", return_value=type("_O", (), {"open": staticmethod(side_effect)})()), patch("time.sleep") as sleep_mock:
        res = fb.http_json("GET", "https://example.com", retry_max_attempts=3)
        assert res["code"] == 0
        assert calls["n"] == 2
        sleep_mock.assert_called_once()


def test_http_json_does_not_retry_on_permission() -> None:
    from src.infrastructure import feishu_bitable as fb

    err_body = json.dumps({"code": 99991401, "msg": "no permission"})
    fake_403 = _make_http_error(403, err_body)

    with patch("urllib.request.build_opener", return_value=type("_O", (), {"open": staticmethod(lambda *a, **k: (_ for _ in ()).throw(fake_403))})()), patch("time.sleep") as sleep_mock:
        try:
            fb.http_json("GET", "https://example.com", retry_max_attempts=3)
            assert False, "should raise"
        except fb.FeishuPermissionError:
            pass

        sleep_mock.assert_not_called()


def test_get_tenant_access_token_cache_and_force_refresh() -> None:
    from src.infrastructure import feishu_bitable as fb

    # reset cache
    fb._token_cache.clear()

    body1 = _token_body("t1")
    body2 = _token_body("t2")

    calls = {"n": 0}

    def side_effect(*args, **kwargs):
        calls["n"] += 1
        return _FakeResp(body1 if calls["n"] == 1 else body2)

    with patch("urllib.request.build_opener", return_value=type("_O", (), {"open": staticmethod(side_effect)})()):
        t = fb.get_tenant_access_token("a", "s")
        assert t == "t1"
        # cached
        t_again = fb.get_tenant_access_token("a", "s")
        assert t_again == "t1"
        assert calls["n"] == 1
        # force refresh
        t2 = fb.get_tenant_access_token("a", "s", force_refresh=True)
        assert t2 == "t2"
        assert calls["n"] == 2


def test_get_tenant_access_token_isolated_by_app_credentials() -> None:
    from src.infrastructure import feishu_bitable as fb

    fb._token_cache.clear()

    def side_effect(req, **_kwargs):
        body = json.loads(req.data.decode("utf-8"))
        app_id = body["app_id"]
        return _FakeResp(_token_body(f"token-{app_id}"))

    from unittest.mock import MagicMock

    urlopen_mock = MagicMock(side_effect=side_effect)
    with patch("urllib.request.build_opener", return_value=type("_O", (), {"open": urlopen_mock})()):
        assert fb.get_tenant_access_token("app_a", "secret_a") == "token-app_a"
        assert fb.get_tenant_access_token("app_b", "secret_b") == "token-app_b"
        assert fb.get_tenant_access_token("app_a", "secret_a") == "token-app_a"

    assert urlopen_mock.call_count == 2


def test_get_tenant_access_token_reuses_cache_under_concurrency() -> None:
    from src.infrastructure import feishu_bitable as fb

    fb._token_cache.clear()

    results: list[str] = []

    def _worker() -> None:
        results.append(fb.get_tenant_access_token("app_a", "secret_a"))

    from unittest.mock import MagicMock

    urlopen_mock = MagicMock(return_value=_FakeResp())
    with patch("urllib.request.build_opener", return_value=type("_O", (), {"open": urlopen_mock})()):
        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert results == ["token-app_a"] * 4
    assert urlopen_mock.call_count == 1


def test_with_tenant_token_retry_refreshes_once_on_auth_error() -> None:
    from src.infrastructure import feishu_bitable as fb

    calls: list[tuple[str, bool]] = []

    def fake_get_tenant_access_token(app_id: str, app_secret: str, *, force_refresh: bool = False) -> str:
        calls.append((f"{app_id}:{app_secret}", force_refresh))
        return "fresh-token" if force_refresh else "stale-token"

    attempts = {"n": 0}

    def fn(token: str) -> str:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise fb.FeishuAuthError("expired")
        return token

    with patch.object(fb, "get_tenant_access_token", side_effect=fake_get_tenant_access_token):
        out = fb.with_tenant_token_retry("app", "secret", fn)

    assert out == "fresh-token"
    assert calls == [("app:secret", False), ("app:secret", True)]
    assert attempts["n"] == 2


def test_with_tenant_token_retry_does_not_refresh_non_auth_errors() -> None:
    from src.infrastructure import feishu_bitable as fb

    attempts = {"n": 0}

    def fn(_token: str) -> str:
        attempts["n"] += 1
        raise fb.FeishuPermissionError("denied")

    with patch.object(fb, "get_tenant_access_token", return_value="token") as token_mock:
        try:
            fb.with_tenant_token_retry("app", "secret", fn)
            assert False, "should raise"
        except fb.FeishuPermissionError:
            pass

    token_mock.assert_called_once_with("app", "secret")
    assert attempts["n"] == 1


def test_http_json_logs_warn_retries_when_rate_limited() -> None:
    from src.infrastructure import feishu_bitable as fb

    ok_body = json.dumps({"code": 0, "msg": "ok", "data": {"x": 1}}).encode("utf-8")
    err_body = json.dumps({"code": 99991400, "msg": "rate limit"})
    fake_429 = _make_http_error(429, err_body)

    calls = {"n": 0}
    logs = []

    def logger(entry):
        logs.append(entry)

    def side_effect(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise fake_429
        return _FakeResp(ok_body)

    with patch("urllib.request.build_opener", return_value=type("_O", (), {"open": staticmethod(side_effect)})()), patch("time.sleep"):
        res = fb.http_json("GET", "https://example.com/path?a=b", retry_max_attempts=3, log_fn=logger)
        assert res["code"] == 0

    assert calls["n"] == 2
    assert any(item.get("level") == "warn" for item in logs)
    warn = next(item for item in logs if item.get("level") == "warn")
    assert warn["category"] == "rate_limit"
    assert warn["http_status"] == 429
    assert warn["feishu_code"] == 99991400
    assert warn["url_path"] == "example.com/path"


def test_http_json_logs_error_when_all_retries_fail() -> None:
    from src.infrastructure import feishu_bitable as fb

    err_body = json.dumps({"code": 0, "msg": "server error"})
    fake_500 = _make_http_error(500, err_body)

    calls = {"n": 0}
    logs = []

    def logger(entry):
        logs.append(entry)

    def side_effect(*args, **kwargs):
        calls["n"] += 1
        raise fake_500

    with patch("urllib.request.build_opener", return_value=type("_O", (), {"open": staticmethod(side_effect)})()), patch("time.sleep"):
        try:
            fb.http_json("GET", "https://example.com/other", retry_max_attempts=2, log_fn=logger)
            assert False, "should raise"
        except fb.FeishuTransientError:
            pass

    assert calls["n"] == 2
    assert any(item.get("level") == "error" for item in logs)
    err = next(item for item in logs if item.get("level") == "error")
    assert err["attempt"] == 2
    assert err["max_attempts"] == 2
    assert err["category"] == "transient"
    assert err["url_path"] == "example.com/other"


def test_get_tenant_access_token_ack_fast_path_skips_busy_lock() -> None:
    from datetime import timedelta

    from src.infrastructure import feishu_bitable as fb

    fb._token_cache.clear()
    fb._token_cache[("app", "secret")] = {
        "token": "cached-token",
        "expire_at": fb._now_utc() + timedelta(hours=1),
    }

    fb._token_lock.acquire()
    try:
        assert fb.get_tenant_access_token("app", "secret", lock_timeout=0.0) == "cached-token"
    finally:
        fb._token_lock.release()


def test_get_tenant_access_token_ack_fails_fast_when_refresh_lock_busy() -> None:
    from src.infrastructure import feishu_bitable as fb

    fb._token_cache.clear()
    fb._token_lock.acquire()
    try:
        with patch.object(fb, "http_json") as http_mock:
            with pytest.raises(fb.FeishuTransientError) as _caught:
                fb.get_tenant_access_token("app", "secret", lock_timeout=0.0)
            exc = _caught.value
            assert exc.response["error_type"] == "token_lock_timeout"
            http_mock.assert_not_called()
    finally:
        fb._token_lock.release()


def test_get_tenant_access_token_forwards_custom_http_budget() -> None:
    from src.infrastructure import feishu_bitable as fb

    fb._token_cache.clear()
    calls: list[dict] = []

    def _http_json(method, url, payload, **kwargs):
        calls.append({"method": method, "url": url, "payload": payload, **kwargs})
        return {"code": 0, "tenant_access_token": "token", "expire": 7200}

    with patch.object(fb, "http_json", side_effect=_http_json):
        out = fb.get_tenant_access_token(
            "app",
            "secret",
            timeout=2,
            retry_max_attempts=1,
            lock_timeout=0.0,
        )

    assert out == "token"
    assert calls[0]["timeout"] == 2
    assert calls[0]["retry_max_attempts"] == 1


def test_with_tenant_token_retry_forwards_optional_budget() -> None:
    from src.infrastructure import feishu_bitable as fb

    calls: list[dict] = []

    def _get_token(app_id: str, app_secret: str, **kwargs) -> str:
        calls.append({"app_id": app_id, "app_secret": app_secret, **kwargs})
        return "token"

    with patch.object(fb, "get_tenant_access_token", side_effect=_get_token):
        out = fb.with_tenant_token_retry(
            "app",
            "secret",
            lambda token: token,
            token_timeout=2,
            token_retry_max_attempts=1,
            token_lock_timeout=0.0,
        )

    assert out == "token"
    assert calls == [
        {
            "app_id": "app",
            "app_secret": "secret",
            "timeout": 2,
            "retry_max_attempts": 1,
            "lock_timeout": 0.0,
        }
    ]
