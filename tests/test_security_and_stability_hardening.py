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

    with patch("urllib.request.build_opener") as mock_open:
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

    fake_err = _FakeHTTPError()
    with patch(
        "urllib.request.build_opener",
        return_value=type("_O", (), {"open": staticmethod(lambda *a, **k: (_ for _ in ()).throw(fake_err))})(),
    ):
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

    with patch("urllib.request.build_opener") as mock_open:
        with pytest.raises(fb.FeishuPermanentError, match="unsupported url scheme"):
            fb.http_json("GET", "file:///etc/passwd", retry_max_attempts=1)
        mock_open.assert_not_called()


def test_exchange_rates_http_get_rejects_non_http_schemes() -> None:
    from src.infrastructure import exchange_rates

    with patch("urllib.request.build_opener") as mock_open:
        with pytest.raises(ValueError, match="unsupported URL scheme"):
            exchange_rates._http_get("file:///etc/passwd")
        mock_open.assert_not_called()


def _load_checkout_ilink_client():
    import importlib.util

    plugin_file = (
        Path(__file__).resolve().parents[1]
        / "plugins/wechat-channel/src/om_wechat_channel/ilink_client.py"
    )
    spec = importlib.util.spec_from_file_location("_test_checkout_ilink_client", plugin_file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_offline_opener_patch(
    responses_by_url: dict[str, tuple[int, dict[str, str], bytes]],
    *,
    opened_fps: list | None = None,
):
    import email.message
    import io
    import urllib.request

    sent_urls: list[str] = []

    class _FakeTransport(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
        def __init__(self) -> None:
            urllib.request.HTTPHandler.__init__(self)

        def _dispatch(self, req: urllib.request.Request):
            url = req.full_url
            sent_urls.append(url)
            status, raw_headers, body = responses_by_url[url]
            hdrs = email.message.Message()
            for key, value in raw_headers.items():
                hdrs[key] = value
            fp = io.BytesIO(body)
            if opened_fps is not None:
                opened_fps.append(fp)
            if 300 <= status < 400:
                return self.parent.error("http", req, fp, status, "Redirect", hdrs)
            resp = urllib.request.addinfourl(fp, hdrs, url, code=status)
            resp.msg = "OK"
            return resp

        http_open = _dispatch
        https_open = _dispatch

    real_build_opener = urllib.request.build_opener

    def _patched_build_opener(*handlers):
        return real_build_opener(_FakeTransport(), *handlers)

    return sent_urls, _patched_build_opener


def test_wechat_ilink_http_json_rejects_non_http_schemes() -> None:
    ilink = _load_checkout_ilink_client()
    from src.application.channels.wechat_clawbot.ilink_client import WechatClawbotError

    with patch("urllib.request.build_opener") as mock_open:
        with pytest.raises(WechatClawbotError, match="unsupported URL scheme") as caught:
            ilink.http_json("POST", "file:///etc/passwd", {"ping": 1})
        assert caught.value.request_attempted is False
        mock_open.assert_not_called()


@pytest.mark.parametrize("header_name", ["Location", "URI"])
def test_malformed_redirect_url_closes_response_and_preserves_error_classification(header_name: str) -> None:
    import urllib.error
    import urllib.request
    from src.application import runtime_bundle as bundle
    from src.application.channels.wechat_clawbot.ilink_client import WechatClawbotError
    from src.infrastructure import exchange_rates, feishu_bitable as fb
    from src.infrastructure.http_json import post_json

    ilink = _load_checkout_ilink_client()
    malformed = "http://[::1/secret-path"

    class _Err(RuntimeError):
        def __init__(self, message: str, *, http_status=None, response=None) -> None:
            super().__init__(message)

    responses = {"https://api.example.com/v1/responses": (302, {header_name: malformed}, b"")}

    fps: list = []
    sent, patched = _make_offline_opener_patch(responses, opened_fps=fps)
    with patch.object(urllib.request, "build_opener", side_effect=patched):
        with pytest.raises(_Err) as caught:
            post_json(
                "https://api.example.com/v1/responses",
                {},
                headers={"Authorization": "Bearer s"},
                error_cls=_Err,
                error_label="Test API",
                invalid_response_message="invalid json",
            )
    assert sent == ["https://api.example.com/v1/responses"]
    assert len(fps) == 1 and fps[0].closed is True
    assert "secret-path" not in str(caught.value)

    fps = []
    sent, patched = _make_offline_opener_patch(responses, opened_fps=fps)
    with patch.object(urllib.request, "build_opener", side_effect=patched):
        with pytest.raises(fb.FeishuPermanentError) as caught:
            fb.http_json(
                "GET",
                "https://api.example.com/v1/responses",
                headers={"Authorization": "Bearer s"},
                retry_max_attempts=3,
            )
    assert sent == ["https://api.example.com/v1/responses"]
    assert len(fps) == 1 and fps[0].closed is True
    assert "secret-path" not in str(caught.value)

    fps = []
    sent, patched = _make_offline_opener_patch(responses, opened_fps=fps)
    with patch.object(urllib.request, "build_opener", side_effect=patched):
        with pytest.raises(WechatClawbotError) as caught:
            ilink.http_json(
                "POST",
                "https://api.example.com/v1/responses",
                {"ping": 1},
                headers={"Authorization": "Bearer s"},
            )
    assert caught.value.request_attempted is True
    assert sent == ["https://api.example.com/v1/responses"]
    assert len(fps) == 1 and fps[0].closed is True
    assert "secret-path" not in str(caught.value)

    fps = []
    sent, patched = _make_offline_opener_patch(responses, opened_fps=fps)
    with patch.object(urllib.request, "build_opener", side_effect=patched):
        with pytest.raises(urllib.error.URLError) as caught:
            exchange_rates._http_get("https://api.example.com/v1/responses")
    assert sent == ["https://api.example.com/v1/responses"]
    assert len(fps) == 1 and fps[0].closed is True
    assert "secret-path" not in str(caught.value)

    meta_url = f"https://api.github.com/repos/{bundle.REPOSITORY}/releases/latest"
    for bad_target in (malformed, "https://cdn.example:bad/asset", "https://cdn.example:99999/asset", "https://:443/asset"):
        fps = []
        sent, patched = _make_offline_opener_patch({meta_url: (302, {header_name: bad_target}, b"")}, opened_fps=fps)
        with patch.object(bundle, "build_opener", side_effect=patched):
            with pytest.raises(bundle.RuntimeBundleError, match="redirected outside HTTPS") as caught:
                bundle._read_json(meta_url)
        assert sent == [meta_url]
        assert len(fps) == 1 and fps[0].closed is True
        assert "secret-path" not in str(caught.value)

    # Legitimate HTTPS redirect with explicit port succeeds.
    valid_port_target = "https://objects.githubusercontent.com:443/release.json"
    sent, patched = _make_offline_opener_patch(
        {
            meta_url: (302, {header_name: valid_port_target}, b""),
            valid_port_target: (200, {}, b'{"tag_name": "v1.2.3"}'),
        }
    )
    with patch.object(bundle, "build_opener", side_effect=patched):
        assert bundle._read_json(meta_url) == {"tag_name": "v1.2.3"}
    assert sent == [meta_url, valid_port_target]


def test_runtime_bundle_install_sitecustomize_routes_build_opener_offline(tmp_path: Path) -> None:
    import json
    import os
    import subprocess
    import sys

    from src.application import runtime_bundle as bundle

    sandbox = tmp_path / "offline-transport"
    sandbox.mkdir()
    meta_path = sandbox / "release.json"
    meta_path.write_text(
        json.dumps({"tag_name": "v1.2.3", "draft": False, "prerelease": False, "assets": []}),
        encoding="utf-8",
    )
    release_url = f"https://api.github.com/repos/{bundle.REPOSITORY}/releases/tags/v1.2.3"
    (sandbox / "routes.json").write_text(json.dumps({release_url: str(meta_path)}), encoding="utf-8")

    # Extract the exact sitecustomize template emitted by test_runtime_bundle_install.py.
    source = (Path(__file__).resolve().parent / "test_runtime_bundle_install.py").read_text(encoding="utf-8")
    marker = "(sandbox / 'sitecustomize.py').write_text(\"\"\""
    start = source.index(marker) + len(marker)
    end = source.index('""")', start)
    (sandbox / "sitecustomize.py").write_text(source[start:end].replace("\\\\n", "\\n"), encoding="utf-8")

    env = dict(os.environ)
    env["PYTHONPATH"] = f"{sandbox}:{Path(__file__).resolve().parents[1]}"
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "from src.application import runtime_bundle as b; print(b.resolve_release('v1.2.3')['tag_name'])",
        ],
        env=env,
        text=True,
    ).strip()
    assert out == "v1.2.3"
    logged = [json.loads(line) for line in (sandbox / "requests.jsonl").read_text(encoding="utf-8").splitlines()]
    assert logged == [release_url]


def test_urlopen_wrappers_cannot_bypass_per_hop_redirect_enforcement() -> None:
    import functools
    import urllib.request
    from src.application import runtime_bundle as bundle
    from src.application.channels.wechat_clawbot.ilink_client import WechatClawbotError
    from src.infrastructure import feishu_bitable as fb
    from src.infrastructure.http_json import post_json

    ilink = _load_checkout_ilink_client()

    class _Err(RuntimeError):
        def __init__(self, message: str, *, http_status=None, response=None) -> None:
            super().__init__(message)

    def _forbid_urlopen(*args, **kwargs):
        raise AssertionError("wrapped urlopen must never bypass policy opener")

    plain_wrapper = functools.partial(_forbid_urlopen)

    @functools.wraps(urllib.request.urlopen)
    def wrapped_meta(*args, **kwargs):
        return _forbid_urlopen(*args, **kwargs)

    responses = {
        "https://api.example.com/v1/responses": (302, {"Location": "https://evil.example/steal"}, b""),
        "https://evil.example/steal": (200, {}, b"{}"),
    }
    meta_url = f"https://api.github.com/repos/{bundle.REPOSITORY}/releases/latest"
    bundle_responses = {
        meta_url: (302, {"Location": "http://insecure.example/hop"}, b""),
    }

    for wrapper in (plain_wrapper, wrapped_meta):
        with patch.object(urllib.request, "urlopen", wrapper):
            sent, patched = _make_offline_opener_patch(responses)
            with patch.object(urllib.request, "build_opener", side_effect=patched):
                with pytest.raises(_Err):
                    post_json(
                        "https://api.example.com/v1/responses",
                        {},
                        headers={"Authorization": "Bearer s"},
                        error_cls=_Err,
                        error_label="Test API",
                        invalid_response_message="invalid json",
                    )
            assert sent == ["https://api.example.com/v1/responses"]

            sent, patched = _make_offline_opener_patch(responses)
            with patch.object(urllib.request, "build_opener", side_effect=patched):
                with pytest.raises(fb.FeishuPermanentError):
                    fb.http_json("GET", "https://api.example.com/v1/responses", headers={"Authorization": "Bearer s"})
            assert sent == ["https://api.example.com/v1/responses"]

            sent, patched = _make_offline_opener_patch(responses)
            with patch.object(urllib.request, "build_opener", side_effect=patched):
                with pytest.raises(WechatClawbotError):
                    ilink.http_json("POST", "https://api.example.com/v1/responses", {}, headers={"Authorization": "Bearer s"})
            assert sent == ["https://api.example.com/v1/responses"]

            sent, patched = _make_offline_opener_patch(bundle_responses)
            with patch.object(bundle, "build_opener", side_effect=patched):
                with pytest.raises(bundle.RuntimeBundleError, match="redirected outside HTTPS"):
                    bundle._read_json(meta_url)
            assert sent == [meta_url]


@pytest.mark.parametrize(
    "redirect_target",
    [
        "https://evil.example/steal",
        "http://api.example.com/v1/responses",
        "ftp://api.example.com/file",
        "file:///etc/passwd",
    ],
)
def test_authenticated_http_adapters_block_unsafe_redirects_before_second_hop(redirect_target: str) -> None:
    import urllib.request
    from src.infrastructure import feishu_bitable as fb
    from src.infrastructure.http_json import post_json

    ilink = _load_checkout_ilink_client()
    from src.application.channels.wechat_clawbot.ilink_client import WechatClawbotError

    class _Err(RuntimeError):
        def __init__(self, message: str, *, http_status=None, response=None) -> None:
            super().__init__(message)
            self.http_status = http_status
            self.response = response

    responses = {
        "https://api.example.com/v1/responses": (302, {"Location": redirect_target}, b""),
        redirect_target: (200, {}, b'{"code": 0, "ok": true}'),
    }

    sent, patched_builder = _make_offline_opener_patch(responses)
    with patch.object(urllib.request, "build_opener", side_effect=patched_builder):
        with pytest.raises(_Err):
            post_json(
                "https://api.example.com/v1/responses",
                {"hello": "world"},
                headers={"Authorization": "Bearer secret-token"},
                error_cls=_Err,
                error_label="Test API",
                invalid_response_message="invalid json",
            )
    assert sent == ["https://api.example.com/v1/responses"]

    sent, patched_builder = _make_offline_opener_patch(responses)
    with patch.object(urllib.request, "build_opener", side_effect=patched_builder):
        with pytest.raises(fb.FeishuPermanentError):
            fb.http_json(
                "GET",
                "https://api.example.com/v1/responses",
                headers={"Authorization": "Bearer tenant-secret"},
                retry_max_attempts=3,
            )
    assert sent == ["https://api.example.com/v1/responses"]

    sent, patched_builder = _make_offline_opener_patch(responses)
    with patch.object(urllib.request, "build_opener", side_effect=patched_builder):
        with pytest.raises(WechatClawbotError) as caught:
            ilink.http_json(
                "POST",
                "https://api.example.com/v1/responses",
                {"ping": 1},
                headers={"Authorization": "Bearer bot-secret"},
            )
        assert caught.value.request_attempted is True
    assert sent == ["https://api.example.com/v1/responses"]


def test_http_adapters_allow_same_origin_redirect_and_exchange_rates_blocks_downgrade() -> None:
    import urllib.error
    import urllib.request
    from src.infrastructure import exchange_rates
    from src.infrastructure.http_json import post_json

    class _Err(RuntimeError):
        def __init__(self, message: str, *, http_status=None, response=None) -> None:
            super().__init__(message)

    responses = {
        "https://api.example.com/v1/responses": (302, {"Location": "/v2/responses"}, b""),
        "https://api.example.com/v2/responses": (200, {}, b'{"ok": true}'),
    }
    sent, patched_builder = _make_offline_opener_patch(responses)
    with patch.object(urllib.request, "build_opener", side_effect=patched_builder):
        res = post_json(
            "https://api.example.com/v1/responses",
            {"hello": "world"},
            headers={"Authorization": "Bearer secret-token"},
            error_cls=_Err,
            error_label="Test API",
            invalid_response_message="invalid json",
        )
    assert res == {"ok": True}
    assert sent == [
        "https://api.example.com/v1/responses",
        "https://api.example.com/v2/responses",
    ]

    fx_downgrade = {
        "https://fx.example.com/rates": (302, {"Location": "http://fx.example.com/rates"}, b""),
        "http://fx.example.com/rates": (200, {}, b"ok"),
    }
    sent, patched_builder = _make_offline_opener_patch(fx_downgrade)
    with patch.object(urllib.request, "build_opener", side_effect=patched_builder):
        with pytest.raises(urllib.error.URLError, match="downgrade"):
            exchange_rates._http_get("https://fx.example.com/rates")
    assert sent == ["https://fx.example.com/rates"]


def test_runtime_bundle_blocks_intermediate_http_downgrade_on_all_endpoints(tmp_path: Path) -> None:
    import hashlib
    from src.application import runtime_bundle as bundle

    payload = b"verified-archive-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    tag = "v1.2.3"
    name = bundle.asset_name(tag, "linux-x86_64")
    asset_url = f"https://github.com/{bundle.REPOSITORY}/releases/download/{tag}/{name}"
    sidecar_url = f"https://github.com/{bundle.REPOSITORY}/releases/download/{tag}/{name}.sha256"
    meta_url = f"https://api.github.com/repos/{bundle.REPOSITORY}/releases/latest"

    # 1. Release metadata HTTPS -> HTTP -> HTTPS must stop before issuing HTTP hop.
    meta_chain = {
        meta_url: (302, {"Location": "http://insecure.example/hop"}, b""),
        "http://insecure.example/hop": (302, {"Location": "https://cdn.example/meta.json"}, b""),
        "https://cdn.example/meta.json": (200, {}, b'{"tag_name": "v1.2.3"}'),
    }
    sent, patched_builder = _make_offline_opener_patch(meta_chain)
    with patch.object(bundle, "build_opener", side_effect=patched_builder):
        with pytest.raises(bundle.RuntimeBundleError, match="redirected outside HTTPS"):
            bundle._read_json(meta_url)
    assert sent == [meta_url]

    # 2. Artifact download HTTPS -> HTTP -> HTTPS must stop before issuing HTTP hop.
    dl_chain = {
        asset_url: (302, {"Location": "http://insecure.example/artifact"}, b""),
        "http://insecure.example/artifact": (302, {"Location": "https://objects.githubusercontent.com/a"}, b""),
        "https://objects.githubusercontent.com/a": (200, {}, payload),
    }
    sent, patched_builder = _make_offline_opener_patch(dl_chain)
    with patch.object(bundle, "build_opener", side_effect=patched_builder):
        with pytest.raises(bundle.RuntimeBundleError, match="redirected outside HTTPS"):
            bundle.download_verified(asset_url, tmp_path / "bundle.tar.gz", digest)
    assert sent == [asset_url]

    # 3. Sidecar .sha256 download HTTPS -> HTTP -> HTTPS must stop before issuing HTTP hop.
    release_without_inline_digest = {
        "tag_name": tag,
        "assets": [
            {"name": name, "state": "uploaded", "browser_download_url": asset_url},
            {"name": name + ".sha256", "state": "uploaded", "browser_download_url": sidecar_url},
        ],
    }
    sidecar_chain = {
        sidecar_url: (302, {"Location": "http://insecure.example/sha256"}, b""),
        "http://insecure.example/sha256": (302, {"Location": "https://objects.githubusercontent.com/sha"}, b""),
        "https://objects.githubusercontent.com/sha": (200, {}, f"{digest}  {name}\n".encode("ascii")),
    }
    sent, patched_builder = _make_offline_opener_patch(sidecar_chain)
    with patch.object(bundle, "build_opener", side_effect=patched_builder):
        with pytest.raises(bundle.RuntimeBundleError, match="redirected outside HTTPS"):
            bundle.download_bundle(release_without_inline_digest, tmp_path / "bundle.tar.gz", platform_name="linux-x86_64")
    assert sent == [sidecar_url]

    # 4. Legitimate HTTPS -> HTTPS CDN redirect succeeds.
    cdn_chain = {
        asset_url: (302, {"Location": "https://objects.githubusercontent.com/a"}, b""),
        "https://objects.githubusercontent.com/a": (200, {}, payload),
    }
    sent, patched_builder = _make_offline_opener_patch(cdn_chain)
    with patch.object(bundle, "build_opener", side_effect=patched_builder):
        out = bundle.download_verified(asset_url, tmp_path / "ok.tar.gz", digest)
    assert out.read_bytes() == payload
    assert sent == [asset_url, "https://objects.githubusercontent.com/a"]


def test_runtime_bundle_read_json_rejects_non_https_and_downgrade_redirect() -> None:
    from src.application import runtime_bundle as bundle

    with patch.object(bundle, "build_opener") as mock_open:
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

    with patch.object(
        bundle,
        "build_opener",
        return_value=type("_O", (), {"open": staticmethod(lambda *a, **k: _DowngradedResp())})(),
    ):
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

    assert strict_json_object(b'{"a": 1, "b": 1.5e2}') == {"a": 1, "b": 150.0}
    with pytest.raises(ValueError, match="duplicate JSON key"):
        strict_json_object(b'{"a": 1, "a": 2}')
    for raw in (b'{"a": NaN}', b'{"a": 1e999}', b'{"a": -1e999}', b'{"arr": [1e999]}'):
        with pytest.raises(ValueError, match="non-finite JSON number"):
            strict_json_object(raw)
    with pytest.raises(ValueError, match="must be an object"):
        strict_json_object(b"[1, 2]", not_object_message="must be an object")


def test_candidate_as_float_preserves_pandas_numeric_strictness_and_bad_cell_isolation() -> None:
    from src.application.candidate_models import _as_float, _as_int

    assert _as_float("1_00") is None
    assert _as_float("１.０") is None
    assert _as_int("4_3") is None
    assert _as_float([1, 2]) is None
    assert _as_float({"bad": 1}) is None
    assert _as_float(10**400) is None
    assert _as_int([1, 2]) is None
    assert _as_int(10**400) is None
    assert _as_float("1.01") == 1.01
    assert _as_int("43") == 43


def test_config_authoring_preflight_timeout_raises_structured_agent_tool_error(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    import yaml
    from src.application import config_authoring_transaction as txn
    AgentToolError = txn.AgentToolError

    doc = {
        "accounts": {"lx": {"type": "futu", "futu_account_id": "12345678"}},
        "markets": {"us": {"accounts": ["lx"], "symbols": ["NVDA"]}},
    }
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(txn.sys, "platform", "darwin")
    monkeypatch.setattr(
        txn.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=["ls", "-lde"], timeout=10)),
    )

    for recovered in ([], [{"audit_id": "prev-tx", "outcome": "rolled_back"}]):
        with pytest.raises(AgentToolError) as caught:
            txn._publish_yaml_config_generation(
                repo_root=Path(__file__).resolve().parents[1],
                config_yaml_path=cfg,
                config_doc=doc,
                runtime_root=tmp_path,
                markets=["us"],
                include_bot=False,
                apply=True,
                backup=False,
                expected_source_sha256=None,
                recovered_transactions=recovered,
            )
        assert caught.value.code == "CONFIG_WRITE_FAILED"
        assert caught.value.details["stage"] == "target_preflight"
        assert caught.value.details["write_applied"] is False
        assert caught.value.details["audit_id"]
        assert caught.value.details["recovered_transactions"] == recovered

    # Also test public publish_yaml_config_generation entering _AuthoringLock with a pending manifest.
    pending_target = tmp_path / "config.us.json"
    pending_target.write_bytes(b'{"old": true}\n')
    source_sha = txn.config_source_sha256(cfg)
    manifest_path = txn._prepare_transaction_manifest(
        transaction_dir=tmp_path / "output_shared" / "state" / "config_authoring_transactions" / "pending-tx-1",
        audit_id="pending-tx-1",
        source_path=cfg,
        before_source_sha=source_sha,
        after_source_sha="f" * 64,
        targets=[{"role": "runtime_us", "path": pending_target, "payload": b'{"new": true}\n'}],
    )
    txn._set_manifest_phase(manifest_path, "committing")
    with pytest.raises(AgentToolError) as lock_caught:
        txn.publish_yaml_config_generation(
            repo_root=Path(__file__).resolve().parents[1],
            config_yaml_path=cfg,
            config_doc=doc,
            runtime_root=tmp_path,
            markets=["us"],
            include_bot=False,
            apply=True,
            backup=False,
        )
    assert lock_caught.value.code == "CONFIG_TRANSACTION_RECOVERY_REQUIRED"
    assert lock_caught.value.details["stage"] == "target_preflight"
    assert lock_caught.value.details["write_applied"] is False
    assert len(lock_caught.value.details["recovered_transactions"]) == 1
    assert lock_caught.value.details["recovered_transactions"][0]["audit_id"] == "pending-tx-1"
    assert pending_target.read_bytes() == b'{"old": true}\n'
    assert manifest_path.exists()

    # Verify custom preflight callback TimeoutExpired is also wrapped cleanly and releases lock.
    with pytest.raises(AgentToolError) as preflight_caught:
        with txn.locked_config_authoring(
            runtime_root=tmp_path,
            preflight=lambda _targets: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=["acl"], timeout=5)),
        ):
            pass
    assert preflight_caught.value.code == "CONFIG_TRANSACTION_RECOVERY_REQUIRED"
    assert preflight_caught.value.details["stage"] == "target_preflight"
    assert preflight_caught.value.details["write_applied"] is False

    # Verify lock was cleanly released by acquiring it non-blockingly.
    import fcntl

    lock_file = tmp_path / "output_shared" / "state" / "config_authoring.lock"
    with lock_file.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def test_merge_required_data_payloads_skips_overflowing_spot_integer() -> None:
    from src.application.required_data_fetching import merge_required_data_payloads

    merged = merge_required_data_payloads(
        symbol="NVDA",
        payloads=[
            {"spot": 10**400, "rows": [], "expirations": []},
            {"spot": 120, "rows": [], "expirations": []},
        ],
    )
    assert merged["spot"] == 120.0

    all_invalid = merge_required_data_payloads(
        symbol="NVDA",
        payloads=[{"spot": 10**400, "rows": [], "expirations": []}],
    )
    assert all_invalid["spot"] is None


def test_delivery_outcome_fields_preserves_numeric_zero_message_id() -> None:
    from src.application.notification_delivery_adapter import delivery_outcome_fields

    outcome = delivery_outcome_fields(
        {"ok": True, "command_ok": True, "message_id": 0, "message": 0},
        reason="r",
        provider="feishu",
        channel="feishu",
        message_len=10,
    )
    assert outcome["message_id"] == "0"
    assert outcome["send_message"] == "0"
    assert outcome["delivery_confirmed"] is True
    assert outcome["status"] == "sent"

    blank = delivery_outcome_fields(
        {"ok": True, "command_ok": True, "message_id": "   ", "message": None},
        reason="r",
        provider="feishu",
        channel="feishu",
        message_len=10,
    )
    assert blank["message_id"] is None
    assert blank["send_message"] is None
    assert blank["delivery_confirmed"] is False
    assert blank["status"] == "unconfirmed"
