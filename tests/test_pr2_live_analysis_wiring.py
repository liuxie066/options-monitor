"""PR-2 live wiring tests: default-on flag, host DeepSeek credential helper, live /prompt, and weekly analysis."""

from __future__ import annotations

import hashlib
import http.server
import json
from pathlib import Path
import socket
import socketserver
import subprocess
import tempfile
import threading
from typing import Any

import pytest

from src.application.analysis.contracts import SNAPSHOT_SCHEMA_VERSION
from src.application.analysis.live_runtime import (
    ANALYSIS_REQUEST_SCHEMA_VERSION,
    PromptAnalysisOutcome,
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
    build_systemctl_cleanup_argvs,
    build_systemctl_start_argv,
)
from src.application.analysis.production_baseline import (
    ANALYSIS_RESULT_SCHEMA_VERSION,
    PRODUCTION_ENTRY_ENABLED_DEFAULT,
    ProductionAnalysisError,
    ProductionModeBUnitConfig,
    SandboxResourceLimits,
)
from src.application.analysis.uds_auth_proxy import UpstreamEndpointConfig
from src.application.analysis_routing import (
    PROMPT_NOT_OPEN_TEXT,
    REDACTED_ANALYSIS_PROMPT,
)
from src.application.bot.control.audit import InboundAuditStore
from src.application.bot.control.contracts import BotInboundRequest
from src.application.bot.control.inbound_service import handle_bot_request
from src.application.inbound import feishu_ws
from src.application.reports.registry import report_definition
from src.application.reports.runner import ReportRunContext, execute_report
from src.interfaces.cli.main import main as cli_main, parse_args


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

    def __init__(self, expected_secret: str) -> None:
        self.expected_secret = expected_secret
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
                # Extract staged request embedded in user message to echo bound run_id/scope/snapshot_sha256.
                user_text = str(body_obj["messages"][-1]["content"])
                meta = json.loads(user_text)
                result_obj = {
                    "schema_version": ANALYSIS_RESULT_SCHEMA_VERSION,
                    "run_id": meta["run_id"],
                    "kind": meta["kind"],
                    "scope": meta["scope"],
                    "snapshot_sha256": meta["snapshot_sha256"],
                    "summary": f"已完成{meta['kind']}分析：当前边界整体稳健。",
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
        # Verify real host secret never leaked into staged files or runtime handoff.
        assert secret not in ctx.input_file.read_text(encoding="utf-8")
        assert secret not in ctx.runtime_file.read_text(encoding="utf-8")
        assert secret not in ctx.service_unit_text
        if staged_req.get("kind") == "weekly":
            snap = staged_req["outbound_package"]["snapshot"]
            facts = staged_req["outbound_package"]["facts"]
            from src.application.analysis.contracts import canonical_json_sha256

            snap_sha = canonical_json_sha256({"snapshot": snap, "facts": facts})
        else:
            from src.application.analysis.contracts import canonical_json_sha256

            snap_sha = canonical_json_sha256(staged_req)

        body = json.dumps(
            {
                "model": "deepseek-chat",
                "stream": False,
                "input": json.dumps(
                    {
                        "run_id": staged_req["run_id"],
                        "kind": staged_req["kind"],
                        "scope": staged_req["scope"],
                        "snapshot_sha256": snap_sha,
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
# 1. Default-on flag & host DeepSeek credential provider
# ---------------------------------------------------------------------------


def test_default_on_flag_and_explicit_opt_out() -> None:
    assert PRODUCTION_ENTRY_ENABLED_DEFAULT is True
    assert is_analysis_enabled(environ={}) is True
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "0"}) is False
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "false"}) is False
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "1"}) is True
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "1"}, explicit=False) is False
    assert is_analysis_enabled(environ={"OM_ANALYSIS_ENABLED": "0"}, explicit=True) is True


def test_host_deepseek_credential_resolution_order_and_zero_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    (cred_dir / "om-llm-deepseek-api-key").write_text("  host-cred-from-systemd\n", encoding="utf-8")

    # 1. Prefer CREDENTIALS_DIRECTORY over env fallback.
    key = read_host_deepseek_api_key(
        environ={"CREDENTIALS_DIRECTORY": str(cred_dir), "DEEPSEEK_API_KEY": "host-cred-from-env"},
        allow_systemd_creds_decrypt=False,
    )
    assert key == "host-cred-from-systemd"

    # 2. Controlled systemd-creds decrypt on Linux when CREDENTIALS_DIRECTORY is absent.
    enc_store = tmp_path / "credstore.encrypted"
    enc_store.mkdir()
    enc_file = enc_store / "om-llm-deepseek-api-key"
    enc_file.write_bytes(b"encrypted-blob")
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="host-cred-from-decrypt\n", stderr="")

    monkeypatch.setattr("src.application.analysis.live_runtime.sys.platform", "linux")
    decrypted = read_host_deepseek_api_key(
        environ={},
        encrypted_store=enc_store,
        run_command=_fake_run,
        allow_systemd_creds_decrypt=True,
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

    # 3. Fallback to explicit environment variable.
    assert (
        read_host_deepseek_api_key(
            environ={"DEEPSEEK_API_KEY": "host-cred-env-fallback"},
            encrypted_store=tmp_path / "missing_store",
        )
        == "host-cred-env-fallback"
    )

    # 4. Missing everywhere fails closed without leaking secrets or paths.
    with pytest.raises(ProductionAnalysisError) as exc:
        read_host_deepseek_api_key(
            environ={},
            encrypted_store=tmp_path / "missing_store",
        )
    assert exc.value.code == "ANALYSIS_CREDENTIAL_MISSING"
    assert "host-cred" not in str(exc.value)


def test_systemctl_sudo_argv_and_non_root_chgrp_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run_id = "0123456789abcdef0123456789abcdef"
    unit = f"om-analysis-modeb@{run_id}.service"
    assert build_systemctl_start_argv(unit) == ("systemctl", "start", "--wait", unit)
    assert build_systemctl_start_argv(unit, use_sudo=True) == (
        "sudo",
        "-n",
        "/usr/bin/systemctl",
        "start",
        "--wait",
        unit,
    )
    assert build_systemctl_cleanup_argvs(unit, use_sudo=True) == (
        ("sudo", "-n", "/usr/bin/systemctl", "stop", unit),
        ("sudo", "-n", "/usr/bin/systemctl", "reset-failed", unit),
    )

    chown_calls: list[tuple[str, int, int]] = []

    def _fake_chown(path: str, uid: int, gid: int) -> None:
        chown_calls.append((path, uid, gid))
        if uid >= 0:
            raise PermissionError("non-root cannot chown uid")

    monkeypatch.setattr("src.application.analysis.production_adapter.sys.platform", "linux")
    monkeypatch.setattr("src.application.analysis.production_adapter.os.chown", _fake_chown)
    _apply_sandbox_ownership(tmp_path, uid=999, gid=988)
    assert chown_calls == [(str(tmp_path), 999, 988), (str(tmp_path), -1, 988)]


# ---------------------------------------------------------------------------
# 2. Live private /prompt wiring, degradation, redaction, and non-blocking concurrency
# ---------------------------------------------------------------------------


def test_live_prompt_end_to_end_via_mode_b_adapter_and_zero_plaintext_in_audit(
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

    # Use short /tmp socket root to stay within macOS AF_UNIX 104-byte path limit.
    with tempfile.TemporaryDirectory(prefix="om_pr2_", dir="/tmp") as short_dir, _MockDeepSeekServer(TEST_UPSTREAM_SECRET) as mock:
        adapter = _make_loopback_adapter(jobs_dir=Path(short_dir) / "jobs", port=mock.port)
        sent_replies: list[dict[str, Any]] = []

        def _runner(**kwargs: Any) -> PromptAnalysisOutcome:
            return run_prompt_analysis(
                question=kwargs["question"],
                market=kwargs["market"],
                real_account_labels=kwargs.get("real_account_labels", ()),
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

        # Audit DB must remain completely free of plaintext prompt, answer, and upstream secret.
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

    # Missing credentials degrade clearly (no fake success, no secret leaked).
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

    # Timeout degrades clearly via injected runner.
    req_timeout = BotInboundRequest(
        text="/prompt 慢分析",
        sender_id="ou_1",
        channel="feishu",
        message_id="om_fail_timeout",
        conversation_id="feishu:oc_1:ou_1",
        config_path=str(example_config_path),
        audit_db=str(audit_db),
        bot_config_path=str(bot_cfg),
        chat_kind="private",
        origin="direct_text",
        native_text="/prompt 慢分析",
        native_message_id="om_fail_timeout",
    )
    timeout_out = handle_bot_request(
        req_timeout,
        allowed_senders="feishu:ou_1",
        analysis_runner=lambda **_kw: PromptAnalysisOutcome(
            ok=False,
            status="failed",
            reason_code="ADAPTER_SANDBOX_TIMEOUT",
            response_text=format_analysis_failure_message("ADAPTER_SANDBOX_TIMEOUT"),
        ),
    )
    assert timeout_out["ok"] is False
    assert timeout_out["error"]["code"] == "ADAPTER_SANDBOX_TIMEOUT"
    assert "超时" in timeout_out["data"]["response_text"]

    # Explicit disable falls back to PROMPT_NOT_OPEN_TEXT.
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


def test_feishu_ws_slow_prompt_does_not_block_deterministic_commands(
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

    prompt_started = threading.Event()
    release_prompt = threading.Event()
    help_replied = threading.Event()
    prompt_replied = threading.Event()
    order: list[str] = []

    def _slow_runner(**_kw: Any) -> PromptAnalysisOutcome:
        prompt_started.set()
        assert release_prompt.wait(timeout=5.0)
        return PromptAnalysisOutcome(ok=True, status="completed", reason_code="OK", response_text="慢分析完成结果")

    def _reply_fn(**kw: Any) -> dict[str, Any]:
        msg_id = str(kw.get("message_id") or "")
        order.append(msg_id)
        if msg_id == "om_det_help":
            help_replied.set()
        elif msg_id == "om_slow_prompt":
            prompt_replied.set()
        return {"code": 0, "data": {"message_id": f"reply_{msg_id}"}}

    def _fake_start_client(*, on_event: Any, **_kw: Any) -> None:
        on_event(_feishu_p2p_payload(text="/prompt 耗时分析", message_id="om_slow_prompt"))
        assert prompt_started.wait(timeout=5.0)
        # While /prompt is blocked inside the analysis worker, /help MUST finish immediately.
        on_event(_feishu_p2p_payload(text="/help", message_id="om_det_help"))
        assert help_replied.wait(timeout=3.0), "deterministic /help was blocked by in-flight /prompt"
        release_prompt.set()
        assert prompt_replied.wait(timeout=5.0)

    feishu_ws.serve_feishu_ws(
        settings,
        reply_fn=_reply_fn,
        reaction_fn=lambda **_kw: {"code": 0},
        analysis_runner=_slow_runner,
        start_client_fn=_fake_start_client,
        lock_path=tmp_path / "ws.lock",
    )

    assert order == ["om_det_help", "om_slow_prompt"]


# ---------------------------------------------------------------------------
# 3. Weekly analysis wiring (om report run config_review & om analysis weekly)
# ---------------------------------------------------------------------------


def test_weekly_analysis_end_to_end_and_primary_report_immutability(tmp_path: Path) -> None:
    configs, prices = _configs_and_prices(tmp_path)
    runtime = tmp_path / "runtime"
    definition = report_definition("config_review")
    assert definition is not None

    with tempfile.TemporaryDirectory(prefix="om_wk_", dir="/tmp") as short_dir, _MockDeepSeekServer(TEST_UPSTREAM_SECRET) as mock:
        adapter = _make_loopback_adapter(jobs_dir=Path(short_dir) / "jobs", port=mock.port)

        from datetime import datetime, timezone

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
        assert len(analysis["items"]) == 1
        assert analysis["items"][0]["market"] == "US"
        assert "已完成weekly分析" in analysis["items"][0]["summary_text"]
        assert mock.received_auth == [f"Bearer {TEST_UPSTREAM_SECRET}"]

        # Analysis artifacts live in <run_dir>/analysis/ and primary report artifacts stay untouched.
        run_dir = Path(result["run_dir"])
        assert (run_dir / "analysis" / "weekly_analysis.json").is_file()
        assert (run_dir / "analysis" / "weekly_analysis.md").is_file()
        assert TEST_UPSTREAM_SECRET not in (run_dir / "analysis" / "weekly_analysis.json").read_text(encoding="utf-8")
        manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        for record in manifest["artifacts"]:
            raw_bytes = (run_dir / record["name"]).read_bytes()
            assert hashlib.sha256(raw_bytes).hexdigest() == record["sha256"]


def test_config_review_primary_report_survives_analysis_failure_and_supports_opt_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    configs, prices = _configs_and_prices(tmp_path)
    runtime = tmp_path / "runtime"
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("OM_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OM_ANALYSIS_ENABLED", raising=False)

    # 1. Default-on with missing credentials: analysis fails cleanly, primary report succeeds with exit code 0.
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
    run_dir = Path(payload["run_dir"])
    assert (run_dir / "report.md").is_file()
    assert (run_dir / "report.json").is_file()
    assert (run_dir / "candidate_evidence.json").is_file()

    # 2. Explicit --no-analysis skips AI analysis cleanly.
    rc_opt_out = cli_main(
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
            "--no-analysis",
            "--json",
        ]
    )
    assert rc_opt_out == 0
    opt_out_payload = json.loads(capsys.readouterr().out)
    assert opt_out_payload["analysis"]["status"] == "skipped"
    assert opt_out_payload["analysis"]["reason_code"] == "PRODUCTION_ENTRY_DISABLED"

    # 3. Standalone `om analysis weekly --no-analysis` CLI works cleanly.
    parsed = parse_args(["analysis", "weekly", "--runtime-root", str(runtime), "--no-analysis", "--json"])
    assert parsed.command == "analysis" and parsed.analysis_command == "weekly"
    rc_cli = cli_main(["analysis", "weekly", "--runtime-root", str(runtime), "--no-analysis", "--json"])
    assert rc_cli == 0
    weekly_out = json.loads(capsys.readouterr().out)
    assert weekly_out["status"] == "skipped"


def test_prompt_request_schema_and_mobile_renderer_boundaries() -> None:
    req = build_prompt_analysis_request(question="分析 NVDA 卖沽风险", market="us")
    assert req.kind == "instant"
    assert req.input_payload["schema_version"] == ANALYSIS_REQUEST_SCHEMA_VERSION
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
