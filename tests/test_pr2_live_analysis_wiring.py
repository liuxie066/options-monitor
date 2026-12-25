"""PR-2 live wiring & F1-F8 boundary regression tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import http.server
import json
from pathlib import Path
import socket
import socketserver
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

import pytest
import yaml

from src.application.analysis.contracts import (
    SNAPSHOT_SCHEMA_VERSION,
    canonical_json_bytes,
    canonical_json_sha256,
)
from src.application.analysis.live_runtime import (
    ANALYSIS_REQUEST_SCHEMA_VERSION,
    PromptAnalysisOutcome,
    WEEKLY_ANALYSIS_GUIDANCE,
    build_prompt_analysis_request,
    format_analysis_failure_message,
    is_analysis_enabled,
    read_host_deepseek_api_key,
    render_analysis_result_for_mobile,
    run_prompt_analysis,
    run_weekly_analysis,
)
from src.application.analysis.production_adapter import (
    ProductionAdapterConfig,
    ProductionModeBAdapter,
    SandboxExecutionContext,
    SandboxExecutionResult,
    _apply_sandbox_ownership,
    _dir_mode,
    _read_regular_result_file,
    _should_use_sudo_for_systemctl,
    build_systemctl_cleanup_argvs,
    build_systemctl_start_argv,
    default_systemd_executor,
)
from src.application.analysis.production_baseline import (
    ANALYSIS_RESULT_SCHEMA_VERSION,
    PRODUCTION_ENTRY_ENABLED_DEFAULT,
    ProductionAnalysisError,
    ProductionModeBUnitConfig,
    SandboxResourceLimits,
    render_production_mode_b_service_unit,
    validate_production_mode_b_service_unit,
)
from src.application.analysis.uds_auth_proxy import UpstreamEndpointConfig
from src.application.analysis_routing import (
    PROMPT_NOT_OPEN_TEXT,
    REDACTED_ANALYSIS_PROMPT,
)
from src.application.bot.control.audit import InboundAuditStore
from src.application.bot.control.contracts import BotInboundRequest
from src.application.bot.control.inbound_service import handle_bot_request
from src.application.config_yaml_init import init_yaml_config
from src.application.inbound import feishu_ws
from src.application.reports.registry import report_definition
from src.application.reports.runner import ReportRunContext, execute_report
from src.application.secret_store.registry import LLM_DEEPSEEK_API_KEY, require_credential_spec
from src.application.service_deploy import render_service_bundle
from src.interfaces.cli.main import main as cli_main, parse_args


REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_UPSTREAM_SECRET = "host-only-upstream-token-never-in-sandbox"


def _sample_unit_config(jobs_root: str = "/var/lib/om-analysis/jobs") -> ProductionModeBUnitConfig:
    return ProductionModeBUnitConfig(
        limits=SandboxResourceLimits(
            file_max="32M",
            memory_high="768M",
            memory_max="1G",
            cpu_quota="100%",
            tasks_max=64,
        ),
        jobs_host_root=jobs_root,
    )


def _uds_post_json(socket_path: Path, path: str, headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5.0)
    try:
        sock.connect(str(socket_path))
        hdr_lines = [f"POST {path} HTTP/1.1", "Host: localhost", f"Content-Length: {len(body)}", "Connection: close"]
        for k, v in headers.items():
            hdr_lines.append(f"{k}: {v}")
        raw = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("ascii") + body
        sock.sendall(raw)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        full = b"".join(chunks)
        head, _, resp_body = full.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
        return int(status_line.split(" ", 2)[1]), resp_body
    finally:
        sock.close()


class _MockDeepSeekServer:
    """Loopback mock DeepSeek /v1/chat/completions server asserting real host key injection."""

    def __init__(self, expected_secret: str, *, summary_suffix: str = "") -> None:
        self.expected_secret = expected_secret
        self.summary_suffix = summary_suffix
        self.received_auth: list[str | None] = []
        self.received_bodies: list[dict[str, Any]] = []
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def __enter__(self) -> _MockDeepSeekServer:
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                outer.received_auth.append(self.headers.get("Authorization"))
                body_obj = json.loads(raw.decode("utf-8"))
                outer.received_bodies.append(body_obj)
                user_text = str(body_obj["messages"][-1]["content"])
                meta = json.loads(user_text)
                result_obj = {
                    "schema_version": ANALYSIS_RESULT_SCHEMA_VERSION,
                    "run_id": meta["run_id"],
                    "kind": meta["kind"],
                    "scope": meta["scope"],
                    "snapshot_sha256": meta["snapshot_sha256"],
                    "summary": f"已完成{meta['kind']}分析：当前边界整体稳健。{outer.summary_suffix}",
                    "evidence_refs": [{"fact_id": "summary.count", "value": 1, "unit": "count"}],
                    "findings": [
                        {
                            "topic": "边界状态",
                            "interpretation": "核心标的缓冲充足，无需立即调整。",
                            "evidence_refs": [{"fact_id": "summary.count", "value": 1, "unit": "count"}],
                        }
                    ],
                    "risks": [{"text": "关注财报前波动率放大。", "evidence_refs": []}],
                    "limitations": [{"text": "基于当前冻结数据生成。", "evidence_refs": []}],
                }
                reply = {
                    "id": "chatcmpl_pr2_mock",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(result_obj, ensure_ascii=False, separators=(",", ":")),
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 30, "total_tokens": 50},
                }
                encoded = json.dumps(reply, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)


def _make_loopback_adapter(
    *,
    jobs_dir: Path,
    port: int,
    secret: str = TEST_UPSTREAM_SECRET,
    enabled: bool = True,
) -> ProductionModeBAdapter:
    """Mode B loopback adapter that reads snapshot_sha256 strictly from staged runtime.json (F3)."""
    upstream = UpstreamEndpointConfig(
        provider_protocol="deepseek_chat_completions",
        host="127.0.0.1",
        port=port,
        scheme="http",
        path="/v1/chat/completions",
        allowed_hosts=frozenset({"127.0.0.1"}),
        allow_insecure_loopback_http=True,
    )
    cfg = ProductionAdapterConfig(
        unit_config=_sample_unit_config(),
        upstream=upstream,
        allowed_models=frozenset({"deepseek-chat"}),
        jobs_dir=jobs_dir,
        enabled=enabled,
    )

    def _executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
        staged_req = json.loads(ctx.input_file.read_text(encoding="utf-8"))
        staged_runtime = json.loads(ctx.runtime_file.read_text(encoding="utf-8"))
        # Verify real host secret never leaked into staged files or runtime handoff.
        assert secret not in ctx.input_file.read_text(encoding="utf-8")
        assert secret not in ctx.runtime_file.read_text(encoding="utf-8")
        assert secret not in ctx.service_unit_text
        # F3: Sandbox reads exact snapshot_sha256 directly from runtime.json (matching request.json) without guessing.
        assert "snapshot_sha256" in staged_runtime
        assert staged_runtime["snapshot_sha256"] == staged_req["snapshot_sha256"]
        assert staged_runtime["kind"] == staged_req["kind"]
        assert staged_runtime["scope"] == staged_req["scope"]

        body = json.dumps(
            {
                "model": "deepseek-chat",
                "stream": False,
                "input": json.dumps(
                    {
                        "run_id": staged_runtime["run_id"],
                        "kind": staged_runtime["kind"],
                        "scope": staged_runtime["scope"],
                        "snapshot_sha256": staged_runtime["snapshot_sha256"],
                    },
                    ensure_ascii=False,
                ),
            }
        ).encode("utf-8")
        status, resp_body = _uds_post_json(
            ctx.socket_path,
            "/v1/responses",
            {"Authorization": f"Bearer {ctx.dummy_client_token}", "Content-Type": "application/json"},
            body,
        )
        assert status == 200
        parsed = json.loads(resp_body.decode("utf-8"))
        text = parsed["output"][0]["content"][0]["text"]
        ctx.result_file.write_text(text, encoding="utf-8")
        return SandboxExecutionResult(exit_code=0)

    return ProductionModeBAdapter(
        cfg,
        credential_provider=lambda: secret,
        executor=_executor,
        cleanup_executor=lambda _ctx: None,
    )


def _feishu_p2p_payload(*, text: str, sender: str = "ou_1", message_id: str = "om_live_1") -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {"event_id": f"ev_{message_id}", "event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_id": {"open_id": sender}},
            "message": {
                "message_id": message_id,
                "chat_id": "oc_p2p_1",
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
        },
    }


def _configs_and_prices(tmp_path: Path) -> tuple[Path, Path]:
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "user.us.json").write_text(
        json.dumps({"symbols": [{"symbol": "NVDA", "sell_put": {"max_strike": 150}}]}),
        encoding="utf-8",
    )
    prices = tmp_path / "prices.json"
    prices.write_text(
        json.dumps({"generated_at_utc": "2026-12-20T00:00:00Z", "prices": {"NVDA": 173.73}}),
        encoding="utf-8",
    )
    return configs, prices


# ---------------------------------------------------------------------------
# F1: Default-on flag, ECS non-root credential chain, template & service_deploy
# ---------------------------------------------------------------------------


def test_default_on_flag_and_explicit_opt_out() -> None:
    assert PRODUCTION_ENTRY_ENABLED_DEFAULT is True
    assert is_analysis_enabled(environ={}) is True
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "0"}) is False
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "false"}) is False
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "1"}) is True
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "1"}, explicit=False) is False
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "0"}, explicit=True) is True


def test_f1_config_review_template_and_registry_deliver_deepseek_credential() -> None:
    template_path = REPO_ROOT / "deploy" / "systemd" / "options-monitor-report-config-review.service.template"
    template_text = template_path.read_text(encoding="utf-8")
    exec_pre = next(line for line in template_text.splitlines() if line.startswith("ExecStartPre="))
    exec_stop = next(line for line in template_text.splitlines() if line.startswith("ExecStopPost="))
    assert "--credential-id om-feishu-bot-app-secret" in exec_pre
    assert "--credential-id om-llm-deepseek-api-key" in exec_pre
    assert "--credential-id om-feishu-bot-app-secret" in exec_stop
    assert "--credential-id om-llm-deepseek-api-key" in exec_stop
    assert "LoadCredentialEncrypted=" not in template_text
    assert "options-monitor-report-config-review.service" in require_credential_spec(LLM_DEEPSEEK_API_KEY).affected_services


def test_f1_feature_aware_service_deploy_keeps_deepseek_when_legacy_bot_llm_disabled(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    init_yaml_config(
        repo_root=REPO_ROOT,
        output_config_yaml_path=runtime / "config.yaml",
        runtime_output_dir=runtime,
        markets=["us"],
        account_label="test",
        futu_acc_id="123456",
        us_symbols=["AAPL"],
        symbol_policies={"AAPL": {"strategy": "csp", "csp_max_strike": 100}},
    )
    cfg_yaml = runtime / "config.yaml"
    doc = yaml.safe_load(cfg_yaml.read_text(encoding="utf-8"))
    from src.application.bot.control.settings import BotSettings
    from src.application.config_yaml import resolve_yaml_bot_config

    # Simulate post-PR-0b production: bot.enabled=True, legacy bot.llm / model profiles cleared (llm.enabled=False).
    doc["bot"]["enabled"] = True
    doc["bot"].pop("active_model", None)
    doc["bot"].pop("models", None)
    doc["bot"]["llm"] = {"provider": "", "model": ""}
    cfg_yaml.write_text(yaml.safe_dump(doc), encoding="utf-8")
    resolved_bot_cfg, _ = resolve_yaml_bot_config(repo_root=REPO_ROOT, config_path=cfg_yaml)
    assert BotSettings.from_runtime_config(resolved_bot_cfg).llm.enabled is False

    # 1. Default-on analysis keeps llm.deepseek.api_key on options-monitor-feishu-ws.service.
    bundle = render_service_bundle(
        target="systemd",
        repo_root=REPO_ROOT,
        runtime_root=runtime,
        config_yaml=cfg_yaml,
        markets=["us"],
        include_feishu_ws=True,
        include_secret_credentials=True,
        feature_aware_credentials=True,
        secret_credential_store_root=tmp_path / "creds",
    )
    profile = json.loads(next(item["content"] for item in bundle["files"] if item["kind"] == "service_profile"))
    ws_creds = profile["secret_credentials"]["service_credentials"]["options-monitor-feishu-ws.service"]
    assert LLM_DEEPSEEK_API_KEY in ws_creds

    # 2. Explicit OM_ANALYSIS_ENABLED=0 in env file allows pruning llm.deepseek.api_key when legacy llm is disabled.
    env_file = runtime / "options-monitor.env"
    env_file.write_text("OM_ANALYSIS_ENABLED=0\n", encoding="utf-8")
    disabled_bundle = render_service_bundle(
        target="systemd",
        repo_root=REPO_ROOT,
        runtime_root=runtime,
        config_yaml=cfg_yaml,
        markets=["us"],
        env_file=env_file,
        include_feishu_ws=True,
        include_secret_credentials=True,
        feature_aware_credentials=True,
        secret_credential_store_root=tmp_path / "creds",
    )
    disabled_profile = json.loads(
        next(item["content"] for item in disabled_bundle["files"] if item["kind"] == "service_profile")
    )
    disabled_ws_creds = disabled_profile["secret_credentials"]["service_credentials"]["options-monitor-feishu-ws.service"]
    assert LLM_DEEPSEEK_API_KEY not in disabled_ws_creds


def test_f1_host_deepseek_credential_resolution_non_root_skips_encrypted_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    (cred_dir / "om-llm-deepseek-api-key").write_text("  host-cred-from-systemd\n", encoding="utf-8")

    # 1. Primary path: $CREDENTIALS_DIRECTORY/om-llm-deepseek-api-key beats env fallback.
    key = read_host_deepseek_api_key(
        environ={"CREDENTIALS_DIRECTORY": str(cred_dir), "DEEPSEEK_API_KEY": "host-cred-from-env"},
        allow_systemd_creds_decrypt=False,
    )
    assert key == "host-cred-from-systemd"

    # 2. Linux non-root MUST skip unreachable /etc/credstore.encrypted systemd-creds decrypt.
    enc_store = tmp_path / "credstore.encrypted"
    enc_store.mkdir()
    enc_file = enc_store / "om-llm-deepseek-api-key"
    enc_file.write_bytes(b"encrypted-blob")
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="host-cred-from-decrypt\n", stderr="")

    with monkeypatch.context() as mp:
        mp.setattr("src.application.analysis.live_runtime.sys.platform", "linux")
        with pytest.raises(ProductionAnalysisError) as non_root_exc:
            read_host_deepseek_api_key(
                environ={},
                encrypted_store=enc_store,
                run_command=_fake_run,
                allow_systemd_creds_decrypt=True,
                geteuid=lambda: 1000,
            )
        assert non_root_exc.value.code == "ANALYSIS_CREDENTIAL_MISSING"
        assert calls == []

        # 3. Linux root (geteuid == 0) is allowed to invoke controlled systemd-creds decrypt.
        decrypted = read_host_deepseek_api_key(
            environ={},
            encrypted_store=enc_store,
            run_command=_fake_run,
            allow_systemd_creds_decrypt=True,
            geteuid=lambda: 0,
        )
        assert decrypted == "host-cred-from-decrypt"
        assert calls == [
            [
                "/usr/bin/systemd-creds",
                "decrypt",
                "--name=om-llm-deepseek-api-key",
                str(enc_file),
                "-",
            ]
        ]

    # 4. Fallback to explicit environment variable.
    assert (
        read_host_deepseek_api_key(
            environ={"DEEPSEEK_API_KEY": "host-cred-env-fallback"},
            encrypted_store=tmp_path / "missing_store",
            geteuid=lambda: 1000,
        )
        == "host-cred-env-fallback"
    )


# ---------------------------------------------------------------------------
# F2: Mode B UMask=0007, setgid preservation, strict gid verification, sudo argv
# ---------------------------------------------------------------------------


def test_f2_mode_b_unit_enforces_umask_0007_and_adapter_permissions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    unit_text = render_production_mode_b_service_unit(_sample_unit_config())
    assert "UMask=0007" in unit_text
    validate_production_mode_b_service_unit(unit_text)
    with pytest.raises(ProductionAnalysisError) as bad_umask:
        validate_production_mode_b_service_unit(unit_text.replace("UMask=0007", "UMask=0022"))
    assert bad_umask.value.code == "UNIT_HARDENING_MISMATCH"

    # Absolute /usr/bin/sudo argv + _should_use_sudo_for_systemctl branches.
    run_id = "0123456789abcdef0123456789abcdef"
    unit = f"om-analysis-modeb@{run_id}.service"
    assert build_systemctl_start_argv(unit) == ("systemctl", "start", "--wait", unit)
    assert build_systemctl_start_argv(unit, use_sudo=True) == (
        "/usr/bin/sudo",
        "-n",
        "/usr/bin/systemctl",
        "start",
        "--wait",
        unit,
    )
    assert build_systemctl_cleanup_argvs(unit, use_sudo=True) == (
        ("/usr/bin/sudo", "-n", "/usr/bin/systemctl", "stop", unit),
        ("/usr/bin/sudo", "-n", "/usr/bin/systemctl", "reset-failed", unit),
    )

    # Scope os.chown/os.lstat/os.open patches tightly so pytest tmp_path teardown on Linux never hits mocked os functions.
    with monkeypatch.context() as mp:
        mp.setattr("src.application.analysis.production_adapter.sys.platform", "linux")
        mp.setattr("src.application.analysis.production_adapter.os.geteuid", lambda: 1000)
        mp.delenv("OM_ANALYSIS_NO_SUDO", raising=False)
        assert _should_use_sudo_for_systemctl() is True
        assert _dir_mode(0o750) == (0o750 | stat.S_ISGID)
        assert _dir_mode(0o770) == (0o770 | stat.S_ISGID)
        mp.setenv("OM_ANALYSIS_NO_SUDO", "1")
        assert _should_use_sudo_for_systemctl() is False
        mp.delenv("OM_ANALYSIS_NO_SUDO", raising=False)

        # _apply_sandbox_ownership falls back to chgrp(-1, gid), then fails closed if st_gid still mismatches.
        chown_calls: list[tuple[str, int, int]] = []

        def _fake_chown_ok(path: str, uid: int, gid: int) -> None:
            chown_calls.append((path, uid, gid))
            if uid >= 0:
                raise PermissionError("non-root cannot chown uid")

        mp.setattr("src.application.analysis.production_adapter.os.chown", _fake_chown_ok)
        mp.setattr(
            "src.application.analysis.production_adapter.os.lstat",
            lambda _p, *_a, **_kw: type("_St", (), {"st_gid": 988})(),
        )
        _apply_sandbox_ownership(tmp_path, uid=999, gid=988, require_gid=True)
        assert chown_calls == [(str(tmp_path), 999, 988), (str(tmp_path), -1, 988)]

        mp.setattr(
            "src.application.analysis.production_adapter.os.lstat",
            lambda _p, *_a, **_kw: type("_St", (), {"st_gid": 1000})(),
        )
        with pytest.raises(ProductionAnalysisError) as gid_err:
            _apply_sandbox_ownership(tmp_path, uid=999, gid=988, require_gid=True)
        assert gid_err.value.code == "ADAPTER_SANDBOX_GID_MISMATCH"

    # PermissionError reading /out/result.json maps to ADAPTER_RESULT_PERMISSION_DENIED (not MISSING).
    result_file = tmp_path / "result.json"
    result_file.write_text("{}", encoding="utf-8")

    def _deny_open(*_args: Any, **_kwargs: Any) -> int:
        raise PermissionError("EACCES")

    with monkeypatch.context() as mp:
        mp.setattr("src.application.analysis.production_adapter.os.open", _deny_open)
        with pytest.raises(ProductionAnalysisError) as perm_err:
            _read_regular_result_file(result_file, max_bytes=65536)
        assert perm_err.value.code == "ADAPTER_RESULT_PERMISSION_DENIED"


# ---------------------------------------------------------------------------
# F3 & live /prompt end-to-end, degradation, F4 cancel/replace, F5 budget, F6 stop
# ---------------------------------------------------------------------------


def test_f3_live_prompt_end_to_end_via_runtime_json_and_zero_plaintext_in_audit(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "inbound.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(
        json.dumps({"bot": {"enabled": True}, "channels": {"feishu": {"enabled": True, "receive_enabled": True}}}),
        encoding="utf-8",
    )
    question_marker = "SECRET_PROMPT_QUESTION_XYZ"

    with tempfile.TemporaryDirectory(prefix="om_pr2_", dir="/tmp") as short_dir, _MockDeepSeekServer(
        TEST_UPSTREAM_SECRET
    ) as mock:
        adapter = _make_loopback_adapter(jobs_dir=Path(short_dir) / "jobs", port=mock.port)
        sent_replies: list[dict[str, Any]] = []

        def _runner(**kwargs: Any) -> PromptAnalysisOutcome:
            return run_prompt_analysis(
                question=kwargs["question"],
                market=kwargs["market"],
                real_account_labels=kwargs.get("real_account_labels", ()),
                run_id=kwargs.get("run_id"),
                cancel_event=kwargs.get("cancel_event"),
                cancel_check=kwargs.get("cancel_check"),
                adapter=adapter,
            )

        settings = feishu_ws.FeishuWsSettings(
            config_path=str(example_config_path),
            bot_config_path=str(bot_cfg),
            audit_db=str(audit_db),
            allowed_senders="feishu:ou_1",
            app_id="cli_test",
            app_secret="sec_test",
            bot_enabled=True,
        )
        out = feishu_ws.handle_feishu_ws_event(
            _feishu_p2p_payload(text=f"/prompt {question_marker}", message_id="om_live_prompt_1"),
            settings=settings,
            reply_fn=lambda **kw: (sent_replies.append(kw) or {"code": 0, "data": {"message_id": "om_reply_1"}}),
            reaction_fn=lambda **_kw: {"code": 0},
            analysis_runner=_runner,
        )

        assert out["ok"] is True, out
        assert mock.received_auth == [f"Bearer {TEST_UPSTREAM_SECRET}"]
        assert len(sent_replies) == 1
        delivered_body = str(sent_replies[0].get("text") or sent_replies[0].get("content") or "")
        assert "已完成instant分析" in delivered_body
        assert "边界状态" in delivered_body
        assert TEST_UPSTREAM_SECRET not in delivered_body

        # Audit DB (both inbound_command_audit and bot_runs) must stay 100% free of prompt/answer/secret plaintext.
        db_bytes = audit_db.read_bytes()
        assert question_marker.encode("utf-8") not in db_bytes
        assert TEST_UPSTREAM_SECRET.encode("utf-8") not in db_bytes
        assert "已完成instant分析".encode("utf-8") not in db_bytes
        rows = InboundAuditStore(audit_db).list_recent(limit=5)
        assert rows[0]["raw_text"] == REDACTED_ANALYSIS_PROMPT
        assert rows[0]["decision"] == "analysis_prompt"


def test_live_prompt_failure_degrades_clearly_and_explicit_disable_returns_not_open(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_db = tmp_path / "inbound.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("OM_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OM_ANALYSIS_ENABLED", raising=False)

    req_missing = BotInboundRequest(
        text="/prompt 检查风险",
        sender_id="ou_1",
        channel="feishu",
        message_id="om_fail_cred",
        conversation_id="feishu:oc_1:ou_1",
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        chat_kind="private",
        origin="direct_text",
        native_text="/prompt 检查风险",
        native_message_id="om_fail_cred",
    )
    missing_out = handle_bot_request(req_missing, allowed_senders="feishu:ou_1")
    assert missing_out["ok"] is False
    assert missing_out["error"]["code"] == "ANALYSIS_CREDENTIAL_MISSING"
    assert "DeepSeek 凭据" in missing_out["data"]["response_text"]

    req_disabled = BotInboundRequest(
        text="/prompt 关闭测试",
        sender_id="ou_1",
        channel="feishu",
        message_id="om_disabled_1",
        conversation_id="feishu:oc_1:ou_1",
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        chat_kind="private",
        origin="direct_text",
        native_text="/prompt 关闭测试",
        native_message_id="om_disabled_1",
    )
    disabled_out = handle_bot_request(req_disabled, allowed_senders="feishu:ou_1", analysis_enabled=False)
    assert disabled_out["ok"] is True
    assert disabled_out["data"]["response_text"] == PROMPT_NOT_OPEN_TEXT
    assert disabled_out["data"]["decision"]["reason"] == "analysis_prompt_not_open"
    assert "真实账户名" in format_analysis_failure_message("EGRESS_FORBIDDEN_LITERAL")


def test_f4_feishu_ws_cancel_and_replace_interrupt_inflight_prompt_and_suppress_late_reply(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "inbound.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(
        json.dumps({"bot": {"enabled": True}, "channels": {"feishu": {"enabled": True, "receive_enabled": True}}}),
        encoding="utf-8",
    )
    settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        audit_db=str(audit_db),
        allowed_senders="feishu:ou_1",
        app_id="cli_test",
        app_secret="sec_test",
        bot_enabled=True,
    )

    first_started = threading.Event()
    first_cancelled_detected = threading.Event()
    cancel_replied = threading.Event()
    second_replied = threading.Event()
    help_replied = threading.Event()
    replies: list[tuple[str, str]] = []

    def _runner(**kw: Any) -> PromptAnalysisOutcome:
        question = str(kw.get("question") or "")
        cancel_check = kw.get("cancel_check")
        if "旧问题" in question:
            first_started.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if callable(cancel_check) and cancel_check():
                    first_cancelled_detected.set()
                    return PromptAnalysisOutcome(
                        ok=False,
                        status="cancelled",
                        reason_code="ADAPTER_RUN_CANCELLED",
                        response_text="分析已取消。",
                        run_id=kw.get("run_id"),
                    )
                time.sleep(0.02)
            return PromptAnalysisOutcome(ok=True, status="completed", reason_code="OK", response_text="不应送达的旧答案")
        return PromptAnalysisOutcome(
            ok=True,
            status="completed",
            reason_code="OK",
            response_text="新问题分析已完成",
            run_id=kw.get("run_id"),
        )

    def _reply_fn(**kw: Any) -> dict[str, Any]:
        msg_id = str(kw.get("message_id") or "")
        text = str(kw.get("text") or kw.get("content") or "")
        replies.append((msg_id, text))
        if msg_id == "om_det_help":
            help_replied.set()
        elif msg_id == "om_cancel_1":
            cancel_replied.set()
        elif msg_id == "om_replace_1":
            second_replied.set()
        return {"code": 0, "data": {"message_id": f"reply_{msg_id}"}}

    def _fake_start_client(*, on_event: Any, **_kw: Any) -> None:
        # 1. Start slow /prompt.
        on_event(_feishu_p2p_payload(text="/prompt 旧问题", message_id="om_slow_old"))
        assert first_started.wait(timeout=5.0)
        # 2. Deterministic /help is NOT blocked while /prompt is in flight.
        on_event(_feishu_p2p_payload(text="/help", message_id="om_det_help"))
        assert help_replied.wait(timeout=3.0), "deterministic /help was blocked by in-flight /prompt"
        # 3. Cancel in-flight /prompt via `取消分析` -> interrupts run & suppresses late reply.
        on_event(_feishu_p2p_payload(text="取消分析", message_id="om_cancel_1"))
        assert cancel_replied.wait(timeout=3.0)
        assert first_cancelled_detected.wait(timeout=3.0), "in-flight /prompt did not observe cancel"
        # 4. Also test `取消当前分析，改为 /prompt 新问题` replacement flow.
        first_started.clear()
        first_cancelled_detected.clear()
        on_event(_feishu_p2p_payload(text="/prompt 旧问题二", message_id="om_slow_old_2"))
        assert first_started.wait(timeout=5.0)
        on_event(_feishu_p2p_payload(text="取消当前分析，改为 /prompt 新问题", message_id="om_replace_1"))
        assert first_cancelled_detected.wait(timeout=3.0)
        assert second_replied.wait(timeout=5.0)

    feishu_ws.serve_feishu_ws(
        settings,
        reply_fn=_reply_fn,
        reaction_fn=lambda **_kw: {"code": 0},
        analysis_runner=_runner,
        start_client_fn=_fake_start_client,
        lock_path=tmp_path / "ws.lock",
    )

    replied_ids = [mid for mid, _ in replies]
    assert "om_det_help" in replied_ids
    assert "om_cancel_1" in replied_ids
    assert "om_replace_1" in replied_ids
    # Neither cancelled old prompt may deliver a late reply.
    assert "om_slow_old" not in replied_ids
    assert "om_slow_old_2" not in replied_ids
    cancel_text = next(txt for mid, txt in replies if mid == "om_cancel_1")
    assert "已请求取消当前分析" in cancel_text
    replace_text = next(txt for mid, txt in replies if mid == "om_replace_1")
    assert "新问题分析已完成" in replace_text


def test_f5_budget_separation_and_sqlite_lock_floor_preserve_timeout_reply(
    tmp_path: Path,
    example_config_path: Path,
) -> None:
    audit_db = tmp_path / "inbound.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(
        json.dumps({"bot": {"enabled": True}, "channels": {"feishu": {"enabled": True, "receive_enabled": True}}}),
        encoding="utf-8",
    )
    observed_timeouts: list[float] = []

    # 1. Verify wall_timeout_sec reserves >=25s headroom below 180s request deadline.
    req = BotInboundRequest(
        text="/prompt 预算测试",
        sender_id="ou_1",
        channel="feishu",
        message_id="om_budget_1",
        conversation_id="feishu:oc_1:ou_1",
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        chat_kind="private",
        origin="direct_text",
        native_text="/prompt 预算测试",
        native_message_id="om_budget_1",
        received_monotonic=time.monotonic() - 10.0,
    )
    out = handle_bot_request(
        req,
        allowed_senders="feishu:ou_1",
        analysis_runner=lambda **kw: (
            observed_timeouts.append(float(kw["wall_timeout_sec"]))
            or PromptAnalysisOutcome(ok=True, status="completed", reason_code="OK", response_text="ok")
        ),
    )
    assert out["ok"] is True
    assert observed_timeouts and observed_timeouts[0] <= 146.0

    # 2. Simulate near-180s expiry + brief concurrent SQLite write lock: terminal persistence still succeeds (min_timeout=2.0s).
    def _hold_brief_lock() -> None:
        conn = sqlite3.connect(str(audit_db))
        try:
            conn.execute("BEGIN IMMEDIATE")
            time.sleep(0.25)
            conn.rollback()
        finally:
            conn.close()

    def _runner_crossing_deadline(**_kw: Any) -> PromptAnalysisOutcome:
        locker = threading.Thread(target=_hold_brief_lock)
        locker.start()
        time.sleep(0.05)
        return PromptAnalysisOutcome(
            ok=False,
            status="failed",
            reason_code="ADAPTER_SANDBOX_TIMEOUT",
            response_text=format_analysis_failure_message("ADAPTER_SANDBOX_TIMEOUT"),
        )

    settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        audit_db=str(audit_db),
        allowed_senders="feishu:ou_1",
        app_id="cli_test",
        app_secret="sec_test",
        bot_enabled=True,
    )
    sent: list[dict[str, Any]] = []
    # Received 179.95s ago -> remaining < 0.1s, but terminal complete_message/update_response keeps min_timeout=2.0s.
    res = feishu_ws.handle_feishu_ws_event(
        _feishu_p2p_payload(text="/prompt 临近超时", message_id="om_near_180"),
        settings=settings,
        reply_fn=lambda **kw: (sent.append(kw) or {"code": 0, "data": {"message_id": "om_r_timeout"}}),
        reaction_fn=lambda **_kw: {"code": 0},
        analysis_runner=_runner_crossing_deadline,
        retry_outbox=False,
        received_monotonic=time.monotonic() - 179.95,
    )
    assert res["data"]["outbox_retry"]["reason"] == "worker_outbox_disabled"
    assert len(sent) == 1
    assert "超时" in str(sent[0].get("text") or sent[0].get("content") or "")


def test_f6_graceful_shutdown_interrupts_popen_executor_and_cleans_job_dir(
    tmp_path: Path,
    example_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Verify default_systemd_executor interrupts a long-running Popen process immediately on cancel_event.
    monkeypatch.setattr("src.application.analysis.production_adapter.sys.platform", "linux")
    monkeypatch.setattr(
        "src.application.analysis.production_adapter.build_systemctl_start_argv",
        lambda *_a, **_kw: (sys.executable, "-c", "import time; time.sleep(30)"),
    )
    cancel_ev = threading.Event()
    ctx = SandboxExecutionContext(
        run_id="0123456789abcdef0123456789abcdef",
        unit_name="om-analysis-modeb@0123456789abcdef0123456789abcdef.service",
        input_file=tmp_path / "req.json",
        schema_file=tmp_path / "schema.json",
        runtime_file=tmp_path / "runtime.json",
        out_dir=tmp_path / "out",
        result_file=tmp_path / "out" / "result.json",
        socket_path=tmp_path / "model.sock",
        dummy_client_token="dummy-12345",
        codex_argv=("/bin/codex",),
        service_unit_text="[Service]",
        timeout_sec=30.0,
        cancel_event=cancel_ev,
    )
    threading.Timer(0.15, cancel_ev.set).start()
    started = time.monotonic()
    exec_res = default_systemd_executor(ctx)
    assert exec_res.error_code == "ADAPTER_RUN_CANCELLED"
    assert (time.monotonic() - started) < 3.0

    # 2. End-to-end serve_feishu_ws shutdown interrupts in-flight adapter task, runs cleanup_executor, and deletes job_dir.
    monkeypatch.undo()
    audit_db = tmp_path / "inbound.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(
        json.dumps({"bot": {"enabled": True}, "channels": {"feishu": {"enabled": True, "receive_enabled": True}}}),
        encoding="utf-8",
    )
    settings = feishu_ws.FeishuWsSettings(
        config_path=str(example_config_path),
        bot_config_path=str(bot_cfg),
        audit_db=str(audit_db),
        allowed_senders="feishu:ou_1",
        app_id="cli_test",
        app_secret="sec_test",
        bot_enabled=True,
    )
    exec_started = threading.Event()
    cleanup_called = threading.Event()

    with tempfile.TemporaryDirectory(prefix="om_f6_", dir="/tmp") as short_dir:
        jobs_dir = Path(short_dir) / "jobs"
        upstream = UpstreamEndpointConfig(
            provider_protocol="deepseek_chat_completions",
            host="127.0.0.1",
            port=18999,
            scheme="http",
            path="/v1/chat/completions",
            allowed_hosts=frozenset({"127.0.0.1"}),
            allow_insecure_loopback_http=True,
        )
        cfg = ProductionAdapterConfig(
            unit_config=_sample_unit_config(),
            upstream=upstream,
            allowed_models=frozenset({"deepseek-chat"}),
            jobs_dir=jobs_dir,
            enabled=True,
        )

        def _blocking_executor(s_ctx: SandboxExecutionContext) -> SandboxExecutionResult:
            exec_started.set()
            assert s_ctx.cancel_event is not None
            assert s_ctx.cancel_event.wait(timeout=5.0), "shutdown did not signal cancel_event"
            return SandboxExecutionResult(exit_code=None, timed_out=False, error_code="ADAPTER_RUN_CANCELLED")

        adapter = ProductionModeBAdapter(
            cfg,
            credential_provider=lambda: TEST_UPSTREAM_SECRET,
            executor=_blocking_executor,
            cleanup_executor=lambda _c: cleanup_called.set(),
        )

        def _fake_start_client(*, on_event: Any, **_kw: Any) -> None:
            on_event(_feishu_p2p_payload(text="/prompt 停机清场测试", message_id="om_shutdown_1"))
            assert exec_started.wait(timeout=5.0)
            # Returning triggers serve_feishu_ws finally -> analysis_worker.stop().

        feishu_ws.serve_feishu_ws(
            settings,
            reply_fn=lambda **_kw: {"code": 0, "data": {"message_id": "om_unused"}},
            reaction_fn=lambda **_kw: {"code": 0},
            analysis_runner=lambda **kw: run_prompt_analysis(
                question=kw["question"],
                market=kw["market"],
                run_id=kw.get("run_id"),
                cancel_event=kw.get("cancel_event"),
                cancel_check=kw.get("cancel_check"),
                adapter=adapter,
            ),
            start_client_fn=_fake_start_client,
            lock_path=tmp_path / "ws.lock",
        )

        assert cleanup_called.is_set(), "cleanup_executor was not called on graceful shutdown"
        assert list(jobs_dir.iterdir()) == [], "job directory leaked plaintext request on shutdown"


# ---------------------------------------------------------------------------
# F7 & Weekly analysis wiring, exception isolation, and CLI exit codes
# ---------------------------------------------------------------------------


def test_f3_f7_weekly_analysis_end_to_end_default_word_allowed_and_multi_account_capacity(tmp_path: Path) -> None:
    configs, prices = _configs_and_prices(tmp_path)
    runtime = tmp_path / "runtime"
    definition = report_definition("config_review")
    assert definition is not None

    # 1. No account configured -> synthetic "default" does NOT forbid English word "default" in model output (F7).
    with tempfile.TemporaryDirectory(prefix="om_wk_", dir="/tmp") as short_dir, _MockDeepSeekServer(
        TEST_UPSTREAM_SECRET, summary_suffix=" Using default thresholds."
    ) as mock:
        adapter = _make_loopback_adapter(jobs_dir=Path(short_dir) / "jobs", port=mock.port)
        result = execute_report(
            definition,
            ReportRunContext(
                runtime_root=runtime,
                configs_root=configs,
                prices_file=prices,
                now=datetime.now(timezone.utc),
            ),
            command=["om", "report", "run", "config_review", "--no-deliver"],
            deliver=False,
            weekly_analysis_fn=lambda **kw: run_weekly_analysis(**kw, adapter=adapter),
        )

        assert result["ok"] is True
        assert result["status"] == "succeeded"
        analysis = result["analysis"]
        assert analysis["ok"] is True, analysis
        assert analysis["status"] == "succeeded"
        assert "default thresholds" in analysis["items"][0]["summary_text"]

        run_dir = Path(result["run_dir"])
        assert {p.name for p in run_dir.iterdir() if p.is_file()} == {"report.json", "candidate_evidence.json", "run.json"}
        raw = json.loads((run_dir / "report.json").read_text())
        assert "conclusion" not in raw and "boundary_assessments" not in raw
        assert result["delivery"]["channel"] == "none"
        assert (run_dir / "analysis" / "weekly_analysis.json").is_file()
        assert (run_dir / "analysis" / "weekly_analysis.md").is_file()
        assert TEST_UPSTREAM_SECRET not in (run_dir / "analysis" / "weekly_analysis.json").read_text(encoding="utf-8")
        manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        for record in manifest["artifacts"]:
            raw_bytes = (run_dir / record["name"]).read_bytes()
            assert hashlib.sha256(raw_bytes).hexdigest() == record["sha256"]

        # 2. >2 accounts configured -> explicit ACCOUNT_ALIAS_CAPACITY_EXCEEDED item instead of silent drop (F7).
        three_acct = run_weekly_analysis(
            runtime_root=runtime,
            source_run_id=result["run_id"],
            accounts=["acct1", "acct2", "acct3"],
            adapter=adapter,
        )
        assert three_acct["ok"] is False
        assert three_acct["status"] == "partial"
        assert len(three_acct["items"]) == 3
        assert three_acct["items"][0]["ok"] is True
        assert three_acct["items"][1]["ok"] is True
        assert three_acct["items"][2]["ok"] is False
        assert three_acct["items"][2]["reason_code"] == "ACCOUNT_ALIAS_CAPACITY_EXCEEDED"


def test_config_review_primary_report_survives_analysis_failure_exception_and_cli_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    configs, prices = _configs_and_prices(tmp_path)
    runtime = tmp_path / "runtime"
    definition = report_definition("config_review")
    assert definition is not None
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("OM_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OM_ANALYSIS_ENABLED", raising=False)

    # 1. Unexpected exception inside weekly_analysis_fn never fails or mutates primary config_review report.
    exc_result = execute_report(
        definition,
        ReportRunContext(
            runtime_root=runtime,
            configs_root=configs,
            prices_file=prices,
            now=datetime.now(timezone.utc),
        ),
        command=["om", "report", "run", "config_review", "--no-deliver"],
        deliver=False,
        weekly_analysis_fn=lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert exc_result["ok"] is True
    assert exc_result["status"] == "succeeded"
    assert exc_result["analysis"]["status"] == "failed"
    assert exc_result["analysis"]["reason_code"] == "WEEKLY_ANALYSIS_EXCEPTION"

    # 2. Default-on with missing credentials: primary report exits 0, analysis records ANALYSIS_CREDENTIAL_MISSING.
    rc = cli_main(
        [
            "report",
            "run",
            "config_review",
            "--runtime-root",
            str(runtime),
            "--configs-root",
            str(configs),
            "--prices-file",
            str(prices),
            "--no-deliver",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["status"] == "succeeded"
    assert payload["analysis"]["status"] == "failed"
    assert payload["analysis"]["reason_code"] == "ANALYSIS_CREDENTIAL_MISSING"

    # 3. Standalone `om analysis weekly`: failed -> exit 2, skipped -> exit 0, succeeded -> exit 0.
    parsed = parse_args(["analysis", "weekly", "--runtime-root", str(runtime), "--no-analysis", "--json"])
    assert parsed.command == "analysis" and parsed.analysis_command == "weekly"
    assert cli_main(["analysis", "weekly", "--runtime-root", str(runtime), "--json"]) == 2
    failed_cli = json.loads(capsys.readouterr().out)
    assert failed_cli["status"] == "failed"
    assert cli_main(["analysis", "weekly", "--runtime-root", str(runtime), "--no-analysis", "--json"]) == 0
    skipped_cli = json.loads(capsys.readouterr().out)
    assert skipped_cli["status"] == "skipped"

    monkeypatch.setattr(
        "src.interfaces.cli.analysis_ops.run_weekly_analysis",
        lambda **_kw: {"ok": True, "status": "succeeded", "reason_code": "OK", "items": []},
    )
    assert cli_main(["analysis", "weekly", "--runtime-root", str(runtime), "--json"]) == 0
    ok_cli = json.loads(capsys.readouterr().out)
    assert ok_cli["ok"] is True


def test_prompt_request_schema_and_mobile_renderer_boundaries() -> None:
    req = build_prompt_analysis_request(question="分析 NVDA 卖沽风险", market="us")
    assert req.kind == "instant"
    assert req.input_payload["schema_version"] == ANALYSIS_REQUEST_SCHEMA_VERSION
    assert req.input_payload["snapshot_sha256"] == req.snapshot_sha256
    assert req.scope["market"] == "US"
    assert req.scope["schema_version"] == SNAPSHOT_SCHEMA_VERSION

    rendered = render_analysis_result_for_mobile(
        {
            "summary": "整体可控。",
            "findings": [{"topic": "NVDA", "interpretation": "距离行权价缓冲充足。"}],
            "risks": [{"text": "财报周隐含波动率偏高。"}],
            "limitations": [{"text": "仅基于当前输入。"}],
        },
        max_chars=40,
    )
    assert len(rendered) <= 45
    assert "截断" in rendered


def test_weekly_analysis_high_volume_production_scale_adapter_input_within_96kib(tmp_path: Path) -> None:
    """End-to-end 60 scans x 10 symbols x 2 modes x 20 contracts (~9-10 MiB evidence) stays <= 96 KiB into Mode B adapter."""
    from src.application.reports.strike_metrics import EVIDENCE_SCHEMA, review_window

    symbols_list = ["AAPL", "AMD", "AMZN", "AVGO", "GOOGL", "META", "MSFT", "NFLX", "NVDA", "TSLA"]
    now_dt = datetime(2026, 11, 12, 4, 0, 0, tzinfo=timezone.utc)
    end_cutoff = now_dt - timedelta(minutes=5)
    base_seal = datetime(2026, 11, 9, 1, 0, 0, tzinfo=timezone.utc)
    scan_count = 60
    contracts_per_scope = 20

    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "user.hk.json").write_text('{"symbols":[]}', encoding="utf-8")
    (configs / "user.us.json").write_text(
        json.dumps(
            {
                "symbols": [
                    {
                        "symbol": sym,
                        "sell_put": {"enabled": True, "min_strike": 180 + i * 5, "max_strike": 200 + i * 5},
                        "sell_call": {"enabled": True, "min_strike": 220 + i * 5, "max_strike": 240 + i * 5},
                    }
                    for i, sym in enumerate(symbols_list)
                ]
            }
        ),
        encoding="utf-8",
    )
    prices = tmp_path / "prices.json"
    prices.write_text(
        json.dumps(
            {
                "generated_at_utc": (end_cutoff - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
                "prices": {sym: 210.0 + i * 5.0 for i, sym in enumerate(symbols_list)},
            }
        ),
        encoding="utf-8",
    )

    snapshots: list[dict[str, Any]] = []
    expected_scope_reasons: dict[tuple[str, str], dict[str, int]] = {}
    expected_direction_counts = {
        "put_strike_below_min": 0,
        "put_strike_above_max": 0,
        "call_strike_below_min": 0,
        "call_strike_above_max": 0,
    }
    expected_directional_total = 0

    for scan_idx in range(scan_count):
        sealed_iso = (base_seal + timedelta(hours=scan_idx)).isoformat().replace("+00:00", "Z")
        decisions: list[dict[str, Any]] = []
        scope_keys: list[list[str]] = []
        for s_idx, sym in enumerate(symbols_list):
            p_min, p_max = 180.0 + s_idx * 5.0, 200.0 + s_idx * 5.0
            c_min, c_max = 220.0 + s_idx * 5.0, 240.0 + s_idx * 5.0
            for mode in ("put", "call"):
                scope_keys.append([sym, mode])
                rc = expected_scope_reasons.setdefault((sym, mode), {})
                for c_idx in range(contracts_per_scope):
                    opt = "P" if mode == "put" else "C"
                    contract_sym = f"US.{sym}261120{opt}{int((p_min if mode == 'put' else c_min) + c_idx):06d}"
                    mod = c_idx % 4
                    if mod == 0:
                        accepted = True
                        rejects: list[dict[str, Any]] = []
                    elif mod == 1:
                        accepted = False
                        reason = "put_strike_above_max" if mode == "put" else "call_strike_below_min"
                        thr = p_max if mode == "put" else c_min
                        rejects = [{"reason": reason, "stage": "stage1_hard_constraints", "threshold": thr}]
                        rc[reason] = rc.get(reason, 0) + 1
                        expected_direction_counts[reason] += 1
                        expected_directional_total += 1
                    elif mod == 2:
                        accepted = False
                        reason = "put_strike_below_min" if mode == "put" else "call_strike_above_max"
                        thr = p_min if mode == "put" else c_max
                        rejects = [{"reason": reason, "stage": "stage1_hard_constraints", "threshold": thr}]
                        rc[reason] = rc.get(reason, 0) + 1
                        expected_direction_counts[reason] += 1
                        expected_directional_total += 1
                    else:
                        accepted = False
                        rejects = [{"reason": "spread_too_wide", "stage": "stage1_hard_constraints", "threshold": 0.25}]
                        rc["other"] = rc.get("other", 0) + 1
                    decisions.append(
                        {
                            "candidate_id": f"ev_{scan_idx:02d}_{sym}_{mode}_{c_idx:02d}",
                            "symbol": sym,
                            "strategy_mode": mode,
                            "contract_symbol": contract_sym,
                            "normalized_input": {
                                "policy_min_strike": p_min if mode == "put" else c_min,
                                "policy_max_strike": p_max if mode == "put" else c_max,
                            },
                            "opening_decision": {"accepted": accepted, "rejects": rejects},
                        }
                    )
        snapshots.append(
            {
                "run_id": f"ecs_scan_{scan_idx:03d}",
                "account": "acct_primary_secret",
                "market": "US",
                "sealed_at_utc": sealed_iso,
                "scan_mode": "standard",
                "content_sha256": hashlib.sha256(f"ecs:{scan_idx}".encode()).hexdigest(),
                "strike_boundary_reason_codes_version": 1,
                "universe": {"status": "complete", "affected_scopes": []},
                "scope_keys": scope_keys,
                "candidate_decisions": decisions,
            }
        )

    # Second account snapshot that must stay strictly isolated from account_a export.
    snapshots.append(
        {
            "run_id": "ecs_other_001",
            "account": "acct_other_secret",
            "market": "US",
            "sealed_at_utc": base_seal.isoformat().replace("+00:00", "Z"),
            "scan_mode": "standard",
            "content_sha256": hashlib.sha256(b"ecs:other").hexdigest(),
            "strike_boundary_reason_codes_version": 1,
            "universe": {"status": "complete", "affected_scopes": []},
            "scope_keys": [["AAPL", "put"]],
            "candidate_decisions": [
                {
                    "candidate_id": "other_cand_999",
                    "symbol": "AAPL",
                    "strategy_mode": "put",
                    "contract_symbol": "US.AAPL261120P199000",
                    "normalized_input": {"policy_min_strike": 180.0, "policy_max_strike": 200.0},
                    "opening_decision": {
                        "accepted": False,
                        "rejects": [{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
                    },
                }
            ],
        }
    )

    evidence_file = tmp_path / "candidate_evidence.json"
    evidence_payload = {
        "schema_version": EVIDENCE_SCHEMA,
        "period": review_window(end_cutoff),
        "exported_at_utc": (now_dt - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
        "source": {"runs_root": "/srv/private/options-monitor/output_runs"},
        "snapshots": snapshots,
        "errors": [],
        "excluded_runs": 0,
    }
    evidence_file.write_text(json.dumps(evidence_payload, ensure_ascii=False), encoding="utf-8")
    assert evidence_file.stat().st_size >= 6 * 1024 * 1024

    runtime = tmp_path / "runtime"
    definition = report_definition("config_review")
    assert definition is not None
    report_receipt = execute_report(
        definition,
        ReportRunContext(
            runtime_root=runtime,
            configs_root=configs,
            prices_file=prices,
            candidate_evidence_file=evidence_file,
            now=now_dt,
        ),
        command=["om", "report", "run", "config_review", "--no-deliver"],
        deliver=False,
    )
    assert report_receipt["ok"] is True

    observed_staged_requests: list[tuple[bytes, dict[str, Any], dict[str, Any]]] = []

    with tempfile.TemporaryDirectory(prefix="om_hv_", dir="/tmp") as short_dir, _MockDeepSeekServer(
        TEST_UPSTREAM_SECRET
    ) as mock:
        upstream = UpstreamEndpointConfig(
            provider_protocol="deepseek_chat_completions",
            host="127.0.0.1",
            port=mock.port,
            scheme="http",
            path="/v1/chat/completions",
            allowed_hosts=frozenset({"127.0.0.1"}),
            allow_insecure_loopback_http=True,
        )
        cfg = ProductionAdapterConfig(
            unit_config=_sample_unit_config(),
            upstream=upstream,
            allowed_models=frozenset({"deepseek-chat"}),
            jobs_dir=Path(short_dir) / "jobs",
            enabled=True,
        )
        assert cfg.max_input_bytes == 128 * 1024

        def _inspecting_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
            req_bytes = ctx.input_file.read_bytes()
            staged_req = json.loads(req_bytes.decode("utf-8"))
            staged_runtime = json.loads(ctx.runtime_file.read_text(encoding="utf-8"))
            observed_staged_requests.append((req_bytes, staged_req, staged_runtime))

            assert len(req_bytes) <= 96 * 1024, f"adapter input exceeded 96 KiB: {len(req_bytes)} bytes"
            assert staged_req["analysis_guidance"] == WEEKLY_ANALYSIS_GUIDANCE
            assert staged_runtime["snapshot_sha256"] == staged_req["snapshot_sha256"]
            pkg = staged_req["outbound_package"]
            recomputed_sha = canonical_json_sha256({"snapshot": pkg["snapshot"], "facts": pkg["facts"]})
            assert staged_runtime["snapshot_sha256"] == recomputed_sha

            body = json.dumps(
                {
                    "model": "deepseek-chat",
                    "stream": False,
                    "input": json.dumps(
                        {
                            "run_id": staged_runtime["run_id"],
                            "kind": staged_runtime["kind"],
                            "scope": staged_runtime["scope"],
                            "snapshot_sha256": staged_runtime["snapshot_sha256"],
                        },
                        ensure_ascii=False,
                    ),
                }
            ).encode("utf-8")
            status, resp_body = _uds_post_json(
                ctx.socket_path,
                "/v1/responses",
                {"Authorization": f"Bearer {ctx.dummy_client_token}", "Content-Type": "application/json"},
                body,
            )
            assert status == 200
            parsed = json.loads(resp_body.decode("utf-8"))
            ctx.result_file.write_text(parsed["output"][0]["content"][0]["text"], encoding="utf-8")
            return SandboxExecutionResult(exit_code=0)

        adapter = ProductionModeBAdapter(
            cfg,
            credential_provider=lambda: TEST_UPSTREAM_SECRET,
            executor=_inspecting_executor,
            cleanup_executor=lambda _ctx: None,
        )

        # Run twice to assert end-to-end determinism of snapshot_sha256 & outbound_package bytes.
        first = run_weekly_analysis(
            runtime_root=runtime,
            source_run_id=report_receipt["run_id"],
            markets=["US"],
            accounts=["acct_primary_secret"],
            adapter=adapter,
        )
        second = run_weekly_analysis(
            runtime_root=runtime,
            source_run_id=report_receipt["run_id"],
            markets=["US"],
            accounts=["acct_primary_secret"],
            adapter=adapter,
        )

    assert first["ok"] is True, first
    assert second["ok"] is True, second
    assert len(observed_staged_requests) == 2

    req_bytes_1, req_1, rt_1 = observed_staged_requests[0]
    req_bytes_2, req_2, rt_2 = observed_staged_requests[1]
    assert len(req_bytes_1) <= 96 * 1024
    assert len(req_bytes_2) <= 96 * 1024
    assert rt_1["snapshot_sha256"] == rt_2["snapshot_sha256"]
    assert canonical_json_bytes(req_1["outbound_package"]) == canonical_json_bytes(req_2["outbound_package"])

    # Exact host-aggregated counts inside the actual staged /input/request.json
    snap = req_1["outbound_package"]["snapshot"]
    assert snap["rejection_stats"]["coverage"] == "complete"
    assert snap["rejection_stats"]["decision_count"] == scan_count * len(symbols_list) * 2 * contracts_per_scope
    assert snap["rejection_stats"]["count"] == expected_directional_total
    assert snap["rejection_stats"]["direction_counts"] == expected_direction_counts
    for snap_item in snap["snapshots"]:
        assert "candidate_decisions" not in snap_item
    actual_scope_reasons = {
        (item["symbol"], item["strategy_mode"]): item["reason_counts"]
        for item in snap["candidate_summary"]["scope_summaries"]
    }
    assert actual_scope_reasons == expected_scope_reasons

    # Zero leakage of real accounts, raw contracts, candidate_ids, private paths, or upstream secret
    raw_req_text = req_bytes_1.decode("utf-8")
    for forbidden in (
        "acct_primary_secret",
        "acct_other_secret",
        "ecs_scan_",
        "ecs_other_001",
        "ev_00_AAPL",
        "US.AAPL261120P",
        "/srv/private/",
        TEST_UPSTREAM_SECRET,
    ):
        assert forbidden not in raw_req_text


def test_weekly_analysis_high_volume_20_symbols_with_dte_end_to_end_within_96kib(tmp_path: Path) -> None:
    """[F1/F2] End-to-end 60 scans x 20 symbols x 2 modes x 25 contracts with DTE & all 6 policy keys <= 96 KiB."""
    from src.application.reports.strike_metrics import EVIDENCE_SCHEMA, review_window

    symbols_list = [
        "AAPL", "AMD", "AMZN", "AVGO", "COST",
        "CRM", "GOOGL", "INTC", "JPM", "KO",
        "LLY", "META", "MSFT", "NFLX", "NVDA",
        "ORCL", "PLTR", "QCOM", "TSLA", "TSM",
    ]
    now_dt = datetime(2026, 11, 12, 4, 0, 0, tzinfo=timezone.utc)
    end_cutoff = now_dt - timedelta(minutes=5)
    base_seal = datetime(2026, 11, 9, 1, 0, 0, tzinfo=timezone.utc)
    scan_count = 60
    contracts_per_scope = 25

    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "user.hk.json").write_text('{"symbols":[]}', encoding="utf-8")
    (configs / "user.us.json").write_text(
        json.dumps(
            {
                "symbols": [
                    {
                        "symbol": sym,
                        "sell_put": {
                            "enabled": True,
                            "min_strike": 180 + i * 5,
                            "max_strike": 200 + i * 5,
                            "min_dte": 14,
                            "max_dte": 45,
                        },
                        "sell_call": {
                            "enabled": True,
                            "min_strike": 220 + i * 5,
                            "max_strike": 240 + i * 5,
                            "min_dte": 14,
                            "max_dte": 45,
                        },
                    }
                    for i, sym in enumerate(symbols_list)
                ]
            }
        ),
        encoding="utf-8",
    )
    prices = tmp_path / "prices.json"
    prices.write_text(
        json.dumps(
            {
                "generated_at_utc": (end_cutoff - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
                "prices": {sym: 210.0 + i * 5.0 for i, sym in enumerate(symbols_list)},
            }
        ),
        encoding="utf-8",
    )

    snapshots: list[dict[str, Any]] = []
    expected_scope_reasons: dict[tuple[str, str], dict[str, int]] = {}
    expected_direction_counts = {
        "put_strike_below_min": 0,
        "put_strike_above_max": 0,
        "call_strike_below_min": 0,
        "call_strike_above_max": 0,
    }
    expected_directional_total = 0

    for scan_idx in range(scan_count):
        sealed_iso = (base_seal + timedelta(hours=scan_idx)).isoformat().replace("+00:00", "Z")
        decisions: list[dict[str, Any]] = []
        scope_keys: list[list[str]] = []
        for s_idx, sym in enumerate(symbols_list):
            p_min, p_max = 180.0 + s_idx * 5.0, 200.0 + s_idx * 5.0
            c_min, c_max = 220.0 + s_idx * 5.0, 240.0 + s_idx * 5.0
            full_policy = {
                "policy_min_strike": p_min,
                "policy_max_strike": p_max,
                "policy_put_min_strike": p_min,
                "policy_put_max_strike": p_max,
                "policy_call_min_strike": c_min,
                "policy_call_max_strike": c_max,
            }
            for mode in ("put", "call"):
                scope_keys.append([sym, mode])
                rc = expected_scope_reasons.setdefault((sym, mode), {})
                for c_idx in range(contracts_per_scope):
                    opt = "P" if mode == "put" else "C"
                    contract_sym = f"US.{sym}261120{opt}{int((p_min if mode == 'put' else c_min) + c_idx):06d}"
                    mod = c_idx % 5
                    if mod == 0:
                        accepted = True
                        rejects: list[dict[str, Any]] = []
                    elif mod in (1, 3):
                        accepted = False
                        reason = "put_strike_above_max" if mode == "put" else "call_strike_below_min"
                        thr = p_max if mode == "put" else c_min
                        rejects = [{"reason": reason, "stage": "stage1_hard_constraints", "threshold": thr}]
                        rc[reason] = rc.get(reason, 0) + 1
                        expected_direction_counts[reason] += 1
                        expected_directional_total += 1
                    elif mod == 2:
                        accepted = False
                        reason = "put_strike_below_min" if mode == "put" else "call_strike_above_max"
                        thr = p_min if mode == "put" else c_max
                        rejects = [
                            {"reason": reason, "stage": "stage1_hard_constraints", "threshold": thr},
                            {"reason": "spread_too_wide", "stage": "stage1_hard_constraints", "threshold": 0.25},
                        ]
                        rc[reason] = rc.get(reason, 0) + 1
                        rc["other"] = rc.get("other", 0) + 1
                        expected_direction_counts[reason] += 1
                        expected_directional_total += 1
                    else:
                        accepted = False
                        rejects = [{"reason": "min_open_interest", "stage": "stage1_hard_constraints", "threshold": 50}]
                        rc["other"] = rc.get("other", 0) + 1
                    decisions.append(
                        {
                            "candidate_id": f"ev20_{scan_idx:02d}_{sym}_{mode}_{c_idx:02d}",
                            "symbol": sym,
                            "strategy_mode": mode,
                            "contract_symbol": contract_sym,
                            "normalized_input": full_policy,
                            "opening_decision": {"accepted": accepted, "rejects": rejects},
                        }
                    )
        snapshots.append(
            {
                "run_id": f"ecs20_scan_{scan_idx:03d}",
                "account": "acct20_primary_secret",
                "market": "US",
                "sealed_at_utc": sealed_iso,
                "scan_mode": "standard",
                "content_sha256": hashlib.sha256(f"ecs20:{scan_idx}".encode()).hexdigest(),
                "strike_boundary_reason_codes_version": 1,
                "universe": {"status": "complete", "affected_scopes": []},
                "scope_keys": scope_keys,
                "candidate_decisions": decisions,
            }
        )

    evidence_file = tmp_path / "candidate_evidence_20.json"
    evidence_payload = {
        "schema_version": EVIDENCE_SCHEMA,
        "period": review_window(end_cutoff),
        "exported_at_utc": (now_dt - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
        "source": {"runs_root": "/srv/private/options-monitor/output_runs"},
        "snapshots": snapshots,
        "errors": [],
        "excluded_runs": 0,
    }
    evidence_file.write_text(json.dumps(evidence_payload, ensure_ascii=False), encoding="utf-8")
    assert evidence_file.stat().st_size >= 20 * 1024 * 1024

    runtime = tmp_path / "runtime"
    definition = report_definition("config_review")
    assert definition is not None
    report_receipt = execute_report(
        definition,
        ReportRunContext(
            runtime_root=runtime,
            configs_root=configs,
            prices_file=prices,
            candidate_evidence_file=evidence_file,
            now=now_dt,
        ),
        command=["om", "report", "run", "config_review", "--no-deliver"],
        deliver=False,
    )
    assert report_receipt["ok"] is True

    observed_staged_requests: list[tuple[bytes, dict[str, Any], dict[str, Any]]] = []

    with tempfile.TemporaryDirectory(prefix="om_hv20_", dir="/tmp") as short_dir, _MockDeepSeekServer(
        TEST_UPSTREAM_SECRET
    ) as mock:
        upstream = UpstreamEndpointConfig(
            provider_protocol="deepseek_chat_completions",
            host="127.0.0.1",
            port=mock.port,
            scheme="http",
            path="/v1/chat/completions",
            allowed_hosts=frozenset({"127.0.0.1"}),
            allow_insecure_loopback_http=True,
        )
        cfg = ProductionAdapterConfig(
            unit_config=_sample_unit_config(),
            upstream=upstream,
            allowed_models=frozenset({"deepseek-chat"}),
            jobs_dir=Path(short_dir) / "jobs",
            enabled=True,
        )

        def _inspecting_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
            req_bytes = ctx.input_file.read_bytes()
            staged_req = json.loads(req_bytes.decode("utf-8"))
            staged_runtime = json.loads(ctx.runtime_file.read_text(encoding="utf-8"))
            observed_staged_requests.append((req_bytes, staged_req, staged_runtime))

            assert len(req_bytes) <= 96 * 1024, f"20-symbol adapter input exceeded 96 KiB: {len(req_bytes)} bytes"
            assert staged_runtime["snapshot_sha256"] == staged_req["snapshot_sha256"]
            pkg = staged_req["outbound_package"]
            recomputed_sha = canonical_json_sha256({"snapshot": pkg["snapshot"], "facts": pkg["facts"]})
            assert staged_runtime["snapshot_sha256"] == recomputed_sha

            body = json.dumps(
                {
                    "model": "deepseek-chat",
                    "stream": False,
                    "input": json.dumps(
                        {
                            "run_id": staged_runtime["run_id"],
                            "kind": staged_runtime["kind"],
                            "scope": staged_runtime["scope"],
                            "snapshot_sha256": staged_runtime["snapshot_sha256"],
                        },
                        ensure_ascii=False,
                    ),
                }
            ).encode("utf-8")
            status, resp_body = _uds_post_json(
                ctx.socket_path,
                "/v1/responses",
                {"Authorization": f"Bearer {ctx.dummy_client_token}", "Content-Type": "application/json"},
                body,
            )
            assert status == 200
            parsed = json.loads(resp_body.decode("utf-8"))
            ctx.result_file.write_text(parsed["output"][0]["content"][0]["text"], encoding="utf-8")
            return SandboxExecutionResult(exit_code=0)

        adapter = ProductionModeBAdapter(
            cfg,
            credential_provider=lambda: TEST_UPSTREAM_SECRET,
            executor=_inspecting_executor,
            cleanup_executor=lambda _ctx: None,
        )

        first = run_weekly_analysis(
            runtime_root=runtime,
            source_run_id=report_receipt["run_id"],
            markets=["US"],
            accounts=["acct20_primary_secret"],
            adapter=adapter,
        )
        second = run_weekly_analysis(
            runtime_root=runtime,
            source_run_id=report_receipt["run_id"],
            markets=["US"],
            accounts=["acct20_primary_secret"],
            adapter=adapter,
        )

    assert first["ok"] is True, first
    assert second["ok"] is True, second
    assert len(observed_staged_requests) == 2

    req_bytes_1, req_1, rt_1 = observed_staged_requests[0]
    req_bytes_2, req_2, rt_2 = observed_staged_requests[1]
    assert len(req_bytes_1) <= 96 * 1024
    assert len(req_bytes_2) <= 96 * 1024
    assert rt_1["snapshot_sha256"] == rt_2["snapshot_sha256"]
    assert canonical_json_bytes(req_1["outbound_package"]) == canonical_json_bytes(req_2["outbound_package"])

    snap = req_1["outbound_package"]["snapshot"]
    comp = snap["candidate_summary"]["compaction"]
    assert comp["level"] >= 7
    assert comp["facts_mode"] == "compact"
    assert comp["scope_detail_mode"] == "compact"
    assert snap["rejection_stats"]["coverage"] == "complete"
    assert snap["rejection_stats"]["decision_count"] == scan_count * len(symbols_list) * 2 * contracts_per_scope == 60_000
    assert snap["rejection_stats"]["count"] == expected_directional_total
    assert snap["rejection_stats"]["direction_counts"] == expected_direction_counts
    actual_scope_reasons = {
        (item["symbol"], item["strategy_mode"]): item["reason_counts"]
        for item in snap["candidate_summary"]["scope_summaries"]
    }
    assert actual_scope_reasons == expected_scope_reasons
    for item in snap["candidate_summary"]["scope_summaries"]:
        assert "other" not in item.get("reject_thresholds", {})

    raw_req_text = req_bytes_1.decode("utf-8")
    for forbidden in (
        "acct20_primary_secret",
        "ecs20_scan_",
        "ev20_00_AAPL",
        "US.AAPL261120P",
        "/srv/private/",
        TEST_UPSTREAM_SECRET,
    ):
        assert forbidden not in raw_req_text


def test_bot_host_store_and_inbound_sqlite_enforce_secure_delete_on_zero_free_page_plaintext(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.bot import host_store as host_store_mod
    from src.application.bot.control import audit as audit_mod
    from src.infrastructure import private_storage

    # Control proof: under SQLite PRAGMA secure_delete = OFF, overwriting a >4KB overflow
    # payload leaves plaintext bytes behind in the raw database file (guards against false-pass).
    control_marker = "CONTROL_FREE_PAGE_SECRET_MARKER_1539"
    control_db = tmp_path / "control_off.sqlite3"
    control_conn = sqlite3.connect(str(control_db))
    try:
        control_conn.execute("PRAGMA secure_delete = OFF")
        control_conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        control_conn.execute(
            "INSERT INTO t (id, payload) VALUES (?, ?)",
            ("row1", json.dumps({"text": f"{control_marker}:{'A' * 6000}"})),
        )
        control_conn.execute("INSERT INTO t (id, payload) VALUES (?, ?)", ("row2", "keep-page-live"))
        control_conn.commit()
        control_conn.execute("UPDATE t SET payload = '{}' WHERE id = 'row1'")
        control_conn.commit()
    finally:
        control_conn.close()
    assert control_marker.encode("utf-8") in control_db.read_bytes()

    # Simulate an environment whose SQLite default is PRAGMA secure_delete = 0 (OFF).
    real_connect = private_storage.connect_private_sqlite

    def _connect_default_off(path: str | Path, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(path, **kwargs)
        conn.execute("PRAGMA secure_delete = OFF")
        return conn

    monkeypatch.setattr(host_store_mod, "connect_private_sqlite", _connect_default_off)
    monkeypatch.setattr(audit_mod, "connect_private_sqlite", _connect_default_off)

    audit_db = tmp_path / "bot_audit_secure_delete.sqlite3"
    store = host_store_mod.BotHostStore(audit_db)
    with store._connect() as host_conn:
        assert host_conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    with audit_mod.connect_inbound_sqlite(audit_db) as inbound_conn:
        assert inbound_conn.execute("PRAGMA secure_delete").fetchone()[0] == 1

    marker_delivered = "DELIVERED_SECRET_REPLY_MARKER_1539"
    marker_expired = "EXPIRED_SECRET_REPLY_MARKER_1539"
    store.enqueue_reply(
        delivery_key="feishu:cmd_delivered_1539",
        channel="feishu",
        payload={"text": f"{marker_delivered}:{'B' * 6000}"},
        reply_route="analysis",
    )
    store.enqueue_reply(
        delivery_key="feishu:cmd_expired_1539",
        channel="feishu",
        payload={"text": f"{marker_expired}:{'C' * 6000}"},
        reply_route="analysis",
    )

    claimed = store.claim_reply(delivery_key="feishu:cmd_delivered_1539", channel="feishu")
    assert claimed is not None
    assert store.mark_reply_delivered(
        "feishu:cmd_delivered_1539",
        attempt_count=int(claimed["attempt_count"]),
        receipt={"message_id": "om_msg_1539"},
    )
    purged = store.purge_expired_replies(now="2099-01-01T00:00:00+00:00")
    assert purged >= 1

    db_bytes = audit_db.read_bytes()
    assert marker_delivered.encode("utf-8") not in db_bytes
    assert marker_expired.encode("utf-8") not in db_bytes
