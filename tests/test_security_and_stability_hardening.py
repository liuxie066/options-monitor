from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest


def test_http_json_rejects_non_http_schemes_without_opening() -> None:
    from src.infrastructure.http_json import post_json

    class _Err(RuntimeError):
        def __init__(self, message: str, *, http_status=None, response=None) -> None:
            super().__init__(message)
            self.http_status = http_status
            self.response = response

    with patch("urllib.request.urlopen") as mock_open:
        with pytest.raises(_Err, match="unsupported URL scheme"):
            post_json(
                "file:///etc/passwd",
                {"hello": "world"},
                error_cls=_Err,
                error_label="Test API",
                invalid_response_message="invalid json",
            )
        mock_open.assert_not_called()


def test_http_json_closes_http_error_response() -> None:
    import urllib.error
    from src.infrastructure.http_json import post_json

    class _Err(RuntimeError):
        def __init__(self, message: str, *, http_status=None, response=None) -> None:
            super().__init__(message)
            self.http_status = http_status
            self.response = response

    closed = False

    class _FakeHTTPError(urllib.error.HTTPError):
        def __init__(self) -> None:
            self.code = 502
            self.msg = "Bad Gateway"
            self.hdrs = {}
            self.filename = None

        def read(self) -> bytes:
            return b'{"error": {"message": "upstream down"}}'

        def close(self) -> None:
            nonlocal closed
            closed = True

    with patch("urllib.request.urlopen", side_effect=_FakeHTTPError()):
        with pytest.raises(_Err, match="upstream down"):
            post_json(
                "https://api.example.com/v1/responses",
                {},
                error_cls=_Err,
                error_label="Test API",
                invalid_response_message="invalid json",
            )
    assert closed is True


def test_feishu_bitable_rejects_non_http_schemes() -> None:
    from src.infrastructure import feishu_bitable as fb

    with patch("urllib.request.urlopen") as mock_open:
        with pytest.raises(fb.FeishuPermanentError, match="unsupported url scheme"):
            fb.http_json("GET", "file:///etc/passwd", retry_max_attempts=1)
        mock_open.assert_not_called()


def test_exchange_rates_http_get_rejects_non_http_schemes() -> None:
    from src.infrastructure import exchange_rates

    with patch.object(exchange_rates.urllib_request, "urlopen") as mock_open:
        with pytest.raises(ValueError, match="unsupported URL scheme"):
            exchange_rates._http_get("file:///etc/passwd")
        mock_open.assert_not_called()


def test_wechat_ilink_http_json_rejects_non_http_schemes() -> None:
    from om_wechat_channel.ilink_client import http_json
    from src.application.channels.wechat_clawbot.ilink_client import WechatClawbotError

    with patch("urllib.request.urlopen") as mock_open:
        with pytest.raises(WechatClawbotError, match="unsupported URL scheme") as caught:
            http_json("POST", "file:///etc/passwd", {"ping": 1})
        assert caught.value.request_attempted is False
        mock_open.assert_not_called()


def test_runtime_bundle_read_json_rejects_non_https_and_downgrade_redirect() -> None:
    from src.application import runtime_bundle as bundle

    with patch.object(bundle, "urlopen") as mock_open:
        with pytest.raises(bundle.RuntimeBundleError, match="HTTPS"):
            bundle._read_json("http://api.github.com/repos/example/example/releases/latest")
        mock_open.assert_not_called()

    class _DowngradedResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def geturl(self) -> str:
            return "http://insecure.example.com/release.json"

        def read(self, _n: int = -1) -> bytes:
            return b"{}"

    with patch.object(bundle, "urlopen", return_value=_DowngradedResp()):
        with pytest.raises(bundle.RuntimeBundleError, match="redirected outside HTTPS"):
            bundle._read_json("https://api.github.com/repos/example/example/releases/latest")


def test_healthcheck_sqlite_readers_close_connections_and_escape_uri_chars(tmp_path: Path) -> None:
    from src.application.agent_tools import healthcheck_impl

    special_dir = tmp_path / "dir#with?special%chars"
    special_dir.mkdir(parents=True)
    db_path = special_dir / "audit.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE inbound_command_audit (id INTEGER PRIMARY KEY, channel TEXT, created_at TEXT)")
        conn.execute("INSERT INTO inbound_command_audit (channel, created_at) VALUES ('feishu', '2026-12-26T00:00:00Z')")
        conn.execute("CREATE TABLE inbound_pending_operations (id INTEGER PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO inbound_pending_operations (status) VALUES ('previewed')")
        conn.commit()
    finally:
        conn.close()

    closed_count = 0
    real_connect = sqlite3.connect

    class _TrackingConn(sqlite3.Connection):
        def close(self) -> None:
            nonlocal closed_count
            closed_count += 1
            super().close()

    def _connect(*args, **kwargs):
        kwargs["factory"] = _TrackingConn
        return real_connect(*args, **kwargs)

    with patch.object(healthcheck_impl.sqlite3, "connect", side_effect=_connect):
        audit = healthcheck_impl._read_recent_feishu_audit(db_path, limit=5)
        pending = healthcheck_impl._read_pending_store_status(db_path)

    assert audit["audit_table_present"] is True
    assert audit["recent_count"] == 1
    assert pending["readable"] is True
    assert pending["previewed_count"] == 1
    assert closed_count == 2


def test_incident_cleanup_preview_resolves_home_at_call_time(tmp_path: Path, monkeypatch) -> None:
    from src.application import incident_cleanup_preview as preview

    fake_home = tmp_path / "custom-home"
    opend_logs = fake_home / ".com.futunn.FutuOpenD" / "Log"
    opend_logs.mkdir(parents=True)
    log_file = opend_logs / "sample.ftlog"
    log_file.write_bytes(b"log")
    runtime = tmp_path / "runtime"
    (runtime / "output_shared" / "state").mkdir(parents=True)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(preview, "_open_references", lambda paths, root: {p: [] for p in paths})
    monkeypatch.setattr(preview, "_text_references", lambda paths, roots: {p: [] for p in paths})
    monkeypatch.setattr(preview, "_symlink_references", lambda paths, roots: {p: [] for p in paths})

    result = preview.preview_incident_cleanup(
        runtime_root=runtime,
        tmp_root=tmp_path / "tmp",
        unit_root=tmp_path / "units",
        proc_root=tmp_path / "proc",
    )
    paths = {item["path"] for item in result["items"]}
    assert str(log_file.absolute()) in paths


def test_lazy_pandas_modules_do_not_eagerly_import_pandas() -> None:
    import subprocess
    import sys

    for module in (
        "src.infrastructure.io_utils",
        "src.infrastructure.futu_dataframe",
        "src.application.numeric_helpers",
        "src.application.opend_fetch_config",
        "src.application.option_chain_fetching",
        "src.application.wheel.config",
        "src.application.agent_tools.diagnostics",
        "src.application.agent_tools.runtime",
        "src.application.agent_tools.config",
    ):
        out = subprocess.check_output(
            [sys.executable, "-c", f"import sys, {module}; print('pandas' in sys.modules)"],
            text=True,
        ).strip()
        assert out == "False", f"{module} unexpectedly eagerly imported pandas"


def test_numeric_helpers_handle_python_and_pandas_na_values() -> None:
    import math
    import numpy as np
    import pandas as pd
    from src.application.numeric_helpers import float_or_none, safe_float

    for fn in (float_or_none, safe_float):
        assert fn(None) is None
        assert fn("") is None
        assert fn("abc") is None
        assert fn(float("nan")) is None
        assert fn("nan") is None
        assert fn(np.nan) is None
        assert fn(pd.NA) is None
        assert fn(pd.NaT) is None
        assert fn(42) == 42.0
        assert fn("3.25") == 3.25
        assert math.isinf(fn(float("inf")))


def test_strict_json_object_rejects_duplicate_keys_and_non_finite() -> None:
    from src.application.payload_helpers import strict_json_object

    assert strict_json_object(b'{"a": 1}') == {"a": 1}
    with pytest.raises(ValueError, match="duplicate JSON key"):
        strict_json_object(b'{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="non-finite JSON number"):
        strict_json_object(b'{"a": NaN}')
    with pytest.raises(ValueError, match="must be an object"):
        strict_json_object(b"[1, 2]", not_object_message="must be an object")

