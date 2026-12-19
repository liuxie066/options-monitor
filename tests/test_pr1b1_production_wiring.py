"""Phase 1b-1 offline tests: 1b-0 verified baseline, Option A UDS auth proxy, DeepSeek shim, and Mode B adapter.

All tests run 100% offline with local loopback mock upstreams, synthetic data, injected peer inspectors,
and temporary directories under /tmp. No network calls, no real credentials, no ECS access.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import http.client
import json
from pathlib import Path
import socket
import tempfile
import time
from typing import Any

import pytest

from src.application.analysis.contracts import SNAPSHOT_SCHEMA_VERSION, canonical_json_sha256
from src.application.analysis.production_adapter import (
    PRODUCTION_ENTRY_ENABLED_DEFAULT,
    ProductionAdapterConfig,
    ProductionModeBAdapter,
    ProductionTaskRequest,
    SandboxExecutionContext,
    SandboxExecutionResult,
    build_systemctl_cleanup_argvs,
    build_systemctl_start_argv,
)
from src.application.analysis.production_baseline import (
    ANALYSIS_RESULT_SCHEMA_VERSION,
    ANALYSIS_RESULT_V1_SCHEMA,
    PINNED_CODEX_ARCH,
    PINNED_CODEX_BINARY_SHA256,
    PINNED_CODEX_LIBC,
    PINNED_CODEX_VERSION,
    PRODUCTION_ALLOWED_NETWORK_SYSCALLS,
    PRODUCTION_RUNTIME_MAX_SEC,
    PRODUCTION_SANDBOX_GID,
    PRODUCTION_SANDBOX_UID,
    PRODUCTION_SYSCALL_ALLOW_SPEC,
    PRODUCTION_SYSCALL_DENY_SPEC,
    ProductionAnalysisError,
    ProductionModeBUnitConfig,
    SandboxResourceLimits,
    build_production_codex_argv,
    render_production_mode_b_service_unit,
    validate_production_codex_argv,
    validate_production_mode_b_service_unit,
    verify_pinned_codex_binary_file,
)
from src.application.analysis.trial_1b0.fake_proxy import (
    FakeModelUpstreamServer,
    PeerIdentity,
    build_fake_responses_json,
    build_fake_responses_sse,
)
from src.application.analysis.trial_1b0.loopback_adapter import LoopbackToUdsBridge, _UnixHTTPConnection
from src.application.analysis.uds_auth_proxy import (
    ProductionProxyRunAuth,
    UdsAuthProxyServer,
    UpstreamEndpointConfig,
    _PinnedPublicHTTPSConnection,
    generate_one_time_dummy_token,
    sanitize_responses_request_option_a,
    translate_responses_to_deepseek_chat,
)


RUN_ID = "0123456789abcdef0123456789abcdef"
UNIT_NAME = f"om-analysis@{RUN_ID}.service"
CGROUP = f"0::/omanalysis.slice/{UNIT_NAME}"
TEST_UPSTREAM_SECRET = "host-only-upstream-token-never-in-sandbox"
SCOPE_US_A = {
    "account_alias": "account_a",
    "market": "US",
    "as_of": "2026-12-14T00:00:00Z",
    "schema_version": SNAPSHOT_SCHEMA_VERSION,
}
SNAPSHOT_OBJ = {"scope": SCOPE_US_A, "facts": {"f_aapl_put_reject": 4}}
SNAPSHOT_SHA = canonical_json_sha256(SNAPSHOT_OBJ)

CODEX_0128_BUILTIN_TOOLS: list[dict[str, Any]] = [
    {"type": "function", "name": "shell", "description": "Execute commands via /bin/sh inside sandbox"},
    {"type": "function", "name": "apply_patch", "description": "Apply patch to files"},
    {"type": "function", "name": "update_plan", "description": "Update task plan"},
    {"type": "function", "name": "view_image", "description": "Inspect local image"},
]


def _short_uds_dir() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="om1b1-", dir="/tmp")


def _sample_limits() -> SandboxResourceLimits:
    return SandboxResourceLimits(
        file_max="16M",
        memory_high="768M",
        memory_max="1G",
        cpu_quota="100%",
        tasks_max=64,
        runtime_max_sec=175,
        timeout_stop_sec=5,
    )


def _sample_unit_config() -> ProductionModeBUnitConfig:
    return ProductionModeBUnitConfig(limits=_sample_limits(), loopback_port=18443)


def _valid_result_v1(*, run_id: str = RUN_ID, summary: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": ANALYSIS_RESULT_SCHEMA_VERSION,
        "run_id": run_id,
        "kind": "weekly",
        "scope": dict(SCOPE_US_A),
        "snapshot_sha256": SNAPSHOT_SHA,
        "summary": summary or "Account A US weekly snapshot shows put boundary pressure on AAPL.",
        "evidence_refs": [{"fact_id": "f_aapl_put_reject", "value": 4, "unit": "count"}],
        "findings": [
            {
                "topic": "AAPL sell_put boundary pressure",
                "interpretation": "Observed 4 strike rejections against AAPL put boundary.",
                "evidence_refs": [{"fact_id": "f_aapl_put_reject", "value": 4, "unit": "count"}],
            }
        ],
        "risks": [],
        "limitations": [],
    }


def _valid_peer(_conn: socket.socket) -> PeerIdentity:
    return PeerIdentity(
        pid=4242,
        uid=PRODUCTION_SANDBOX_UID,
        gid=PRODUCTION_SANDBOX_GID,
        cgroup=CGROUP,
        verified_by_linux_kernel=False,
    )


def _uds_request(
    socket_path: Path,
    *,
    method: str = "POST",
    path: str = "/v1/responses",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = _UnixHTTPConnection(str(socket_path), timeout=5.0)
    try:
        try:
            conn.request(method, path, body=body, headers=headers or {})
        except (BrokenPipeError, ConnectionResetError):
            # Server may reject and close immediately after reading headers (e.g. oversize or bad peercred).
            pass
        resp = conn.getresponse()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return int(resp.status), resp_headers, resp.read()
    finally:
        conn.close()


def _extract_sse_completed_text(sse_bytes: bytes) -> str:
    text = sse_bytes.decode("utf-8")
    blocks = [b for b in text.split("\n\n") if b.strip()]
    assert blocks, "empty SSE stream"
    last_data: dict[str, Any] | None = None
    for block in blocks:
        for line in block.split("\n"):
            if line.startswith("data: "):
                obj = json.loads(line[len("data: ") :])
                if obj.get("type") == "response.completed":
                    last_data = obj
    assert last_data is not None, "missing response.completed frame"
    return str(last_data["response"]["output"][0]["content"][0]["text"])


# ---------------------------------------------------------------------------
# 1. Verified 1b-0 Baseline, Codex 0.128.0 Argv & Runner Binary Pin
# ---------------------------------------------------------------------------


def test_verified_1b0_baseline_constants_and_codex_argv() -> None:
    assert PINNED_CODEX_VERSION == "0.128.0"
    assert PINNED_CODEX_ARCH == "x86_64"
    assert PINNED_CODEX_LIBC == "musl"
    assert PINNED_CODEX_BINARY_SHA256 == "ee37d1c34afdc84d4ede02e7593d968fb70e35f82780920a2fef861bf7c9f1d6"
    assert PRODUCTION_SANDBOX_UID == 999
    assert PRODUCTION_SANDBOX_GID == 988
    assert PRODUCTION_RUNTIME_MAX_SEC == 175
    assert PRODUCTION_ENTRY_ENABLED_DEFAULT is False

    argv = build_production_codex_argv(model_id="deepseek-chat")
    assert argv == (
        "/bin/codex",
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "-c",
        'history.persistence="none"',
        "-c",
        "skills.bundled.enabled=false",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--output-schema",
        "/schema/result.json",
        "--output-last-message",
        "/out/result.json",
        "--model",
        "deepseek-chat",
        "-",
    )
    validate_production_codex_argv(argv, real_account_labels=("lx_real_acct",))

    # Reject forbidden flags, floating models, non-stdin, or leaked real account labels.
    with pytest.raises(ProductionAnalysisError, match="INVALID_MODEL_ID"):
        build_production_codex_argv(model_id="deepseek-latest")
    with pytest.raises(ProductionAnalysisError, match="INVALID_CLI_ARGV"):
        validate_production_codex_argv([*argv[:-1], "/input/request.json"])
    with pytest.raises(ProductionAnalysisError, match="FORBIDDEN_CLI_FLAG"):
        validate_production_codex_argv([*argv[:-3], "--yolo", "x", "-"])
    with pytest.raises(Exception):
        validate_production_codex_argv(
            build_production_codex_argv(model_id="lx_real_acct"),
            real_account_labels=("lx_real_acct",),
        )


def test_verify_pinned_codex_binary_file_checks_elf64_and_sha256(tmp_path: Path) -> None:
    # Minimal valid ELF64 little-endian x86_64 header (e_machine = 62)
    elf_x86 = bytearray(128)
    elf_x86[0:6] = b"\x7fELF\x02\x01"
    elf_x86[18:20] = (62).to_bytes(2, "little")
    bin_path = tmp_path / "codex-x86_64"
    bin_path.write_bytes(bytes(elf_x86))
    expected_sha = hashlib.sha256(bytes(elf_x86)).hexdigest()

    assert verify_pinned_codex_binary_file(bin_path, expected_sha256=expected_sha) == expected_sha

    with pytest.raises(ProductionAnalysisError, match="RUNNER_BINARY_SHA256_MISMATCH"):
        verify_pinned_codex_binary_file(bin_path, expected_sha256="0" * 64)

    # Wrong arch (aarch64 = 183)
    elf_arm = bytearray(elf_x86)
    elf_arm[18:20] = (183).to_bytes(2, "little")
    arm_path = tmp_path / "codex-arm64"
    arm_path.write_bytes(bytes(elf_arm))
    with pytest.raises(ProductionAnalysisError, match="RUNNER_BINARY_ARCH_MISMATCH"):
        verify_pinned_codex_binary_file(arm_path, expected_sha256=hashlib.sha256(bytes(elf_arm)).hexdigest())

    # Symlink rejected
    link_path = tmp_path / "codex-link"
    link_path.symlink_to(bin_path)
    with pytest.raises(ProductionAnalysisError, match="SYMLINK_REJECTED"):
        verify_pinned_codex_binary_file(link_path, expected_sha256=expected_sha)


# ---------------------------------------------------------------------------
# 2. Mode B Production Systemd Template Rendering & Validation
# ---------------------------------------------------------------------------


def test_render_and_validate_production_mode_b_unit() -> None:
    cfg = _sample_unit_config()
    unit_text = render_production_mode_b_service_unit(cfg)
    svc = validate_production_mode_b_service_unit(unit_text, expected_loopback_port=18443)

    assert svc["User"] == ["999"]
    assert svc["Group"] == ["988"]
    assert svc["PrivateNetwork"] == ["yes"]
    assert svc["NoNewPrivileges"] == ["yes"]
    assert svc["ProtectProc"] == ["invisible"]
    assert svc["ProcSubset"] == ["pid"]
    assert svc["KillMode"] == ["control-group"]
    assert svc["RuntimeMaxSec"] == ["175s"]
    assert svc["RestrictAddressFamilies"] == ["AF_UNIX AF_INET"]
    assert svc["IPAddressDeny"] == ["any"]
    assert svc["IPAddressAllow"] == ["localhost"]
    assert svc["SystemCallFilter"] == [PRODUCTION_SYSCALL_DENY_SPEC, PRODUCTION_SYSCALL_ALLOW_SPEC]
    assert len(PRODUCTION_ALLOWED_NETWORK_SYSCALLS) == 16
    assert svc["TemporaryFileSystem"] == ["/out/tmp:rw,nosuid,nodev,noexec,size=16M"]
    assert svc["BindPaths"] == ["/run/om-analysis/jobs/%i/out:/out"]
    assert svc["BindReadOnlyPaths"] == [
        "/run/om-analysis/jobs/%i/input:/input",
        "/run/om-analysis-proxy/%i/model.sock:/model.sock",
    ]


@pytest.mark.parametrize(
    ("needle", "replacement", "expected_code"),
    [
        (
            f"SystemCallFilter={PRODUCTION_SYSCALL_DENY_SPEC}\nSystemCallFilter={PRODUCTION_SYSCALL_ALLOW_SPEC}",
            f"SystemCallFilter={PRODUCTION_SYSCALL_ALLOW_SPEC}\nSystemCallFilter={PRODUCTION_SYSCALL_DENY_SPEC}",
            "UNIT_SYSCALL_FILTER_MISMATCH",
        ),
        (
            f"SystemCallFilter={PRODUCTION_SYSCALL_ALLOW_SPEC}",
            f"SystemCallFilter={PRODUCTION_SYSCALL_ALLOW_SPEC} ptrace",
            "UNIT_SYSCALL_FILTER_MISMATCH",
        ),
        ("PrivateNetwork=yes", "PrivateNetwork=no", "UNIT_HARDENING_MISMATCH"),
        ("NoNewPrivileges=yes", "NoNewPrivileges=no", "UNIT_HARDENING_MISMATCH"),
        ("ProtectProc=invisible", "ProtectProc=default", "UNIT_HARDENING_MISMATCH"),
        ("ProcSubset=pid", "ProcSubset=all", "UNIT_HARDENING_MISMATCH"),
        ("RuntimeMaxSec=175s", "RuntimeMaxSec=300s", "UNIT_HARDENING_MISMATCH"),
        ("KillMode=control-group", "KillMode=process", "UNIT_HARDENING_MISMATCH"),
        ("RestrictAddressFamilies=AF_UNIX AF_INET", "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6", "UNIT_HARDENING_MISMATCH"),
        ("User=999", "User=0", "UNIT_IDENTITY_MISMATCH"),
        ("Group=988", "Group=0", "UNIT_IDENTITY_MISMATCH"),
        ("Restart=no", "Restart=no\nEnvironmentFile=/etc/secret.env", "FORBIDDEN_UNIT_DIRECTIVE"),
        ("MemoryMax=1G", "MemoryMax=@MEM_MAX@", "UNRESOLVED_TEMPLATE_PLACEHOLDER"),
    ],
)
def test_mode_b_unit_validator_rejects_hardening_regressions(
    needle: str, replacement: str, expected_code: str
) -> None:
    unit_text = render_production_mode_b_service_unit(_sample_unit_config())
    tampered = unit_text.replace(needle, replacement, 1)
    assert tampered != unit_text
    with pytest.raises(ProductionAnalysisError, match=expected_code):
        validate_production_mode_b_service_unit(tampered)


def test_mode_b_unit_config_rejects_non_run_jobs_root_and_root_uid() -> None:
    with pytest.raises(ProductionAnalysisError, match="INVALID_JOBS_HOST_ROOT"):
        ProductionModeBUnitConfig(limits=_sample_limits(), jobs_host_root="/var/lib/om-analysis/jobs").validate()
    with pytest.raises(ProductionAnalysisError, match="INVALID_SANDBOX_UID"):
        ProductionModeBUnitConfig(limits=_sample_limits(), uid=0).validate()


# ---------------------------------------------------------------------------
# 3. Upstream HTTPS Allowlist & Anti-SSRF DNS Pinning
# ---------------------------------------------------------------------------


def test_upstream_endpoint_config_enforces_https_domain_allowlist() -> None:
    ok_deepseek = UpstreamEndpointConfig(
        provider_protocol="deepseek_chat_completions",
        host="api.deepseek.com",
        path="/v1/chat/completions",
    )
    ok_deepseek.validate()

    ok_openai = UpstreamEndpointConfig(
        provider_protocol="openai_responses",
        host="api.openai.com",
        path="/v1/responses",
    )
    ok_openai.validate()

    with pytest.raises(ProductionAnalysisError, match="PROXY_UPSTREAM_HOST_NOT_ALLOWED"):
        UpstreamEndpointConfig(
            provider_protocol="deepseek_chat_completions",
            host="evil.example.com",
            path="/v1/chat/completions",
        ).validate()

    with pytest.raises(ProductionAnalysisError, match="PROXY_UPSTREAM_HTTPS_REQUIRED"):
        UpstreamEndpointConfig(
            provider_protocol="deepseek_chat_completions",
            scheme="http",
            host="api.deepseek.com",
            path="/v1/chat/completions",
        ).validate()

    with pytest.raises(ProductionAnalysisError, match="PROXY_UPSTREAM_HOST_NOT_ALLOWED"):
        UpstreamEndpointConfig(
            provider_protocol="openai_responses",
            scheme="https",
            host="169.254.169.254",
            path="/v1/responses",
            allowed_hosts=frozenset({"169.254.169.254"}),
        ).validate()

    with pytest.raises(ProductionAnalysisError, match="PROXY_INVALID_UPSTREAM_PATH"):
        UpstreamEndpointConfig(
            provider_protocol="openai_responses",
            host="api.openai.com",
            path="/v1/chat/completions",
        ).validate()


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "127.0.0.1",
        "10.0.0.5",
        "172.16.0.10",
        "192.168.1.1",
        "169.254.169.254",
        "100.100.100.200",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ],
)
def test_pinned_https_connection_blocks_non_public_dns_ips(blocked_ip: str) -> None:
    conn = _PinnedPublicHTTPSConnection(
        "api.deepseek.com",
        443,
        timeout=2.0,
        dns_resolver=lambda _h, _p: [blocked_ip],
    )
    with pytest.raises(ProductionAnalysisError, match="PROXY_UPSTREAM_PRIVATE_IP_FORBIDDEN"):
        conn._resolve_public_ips()


# ---------------------------------------------------------------------------
# 4. Option A UDS Auth Proxy: OpenAI Passthrough & DeepSeek Local Shim
# ---------------------------------------------------------------------------


def test_option_a_openai_responses_passthrough_strips_codex_tools_and_injects_real_cred() -> None:
    result_obj = _valid_result_v1()
    sse_reply = build_fake_responses_sse(result_obj)
    upstream = FakeModelUpstreamServer(
        handler=lambda req: (
            (200, {"Content-Type": "text/event-stream; charset=utf-8"}, sse_reply)
            if req.headers.get("authorization") == f"Bearer {TEST_UPSTREAM_SECRET}"
            else (401, {"Content-Type": "application/json"}, b'{"error":"unauthorized"}')
        )
    )
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"gpt-5.4"}),
                dummy_client_token=dummy,
                expected_cgroup_suffix=UNIT_NAME,
                expected_kind="weekly",
                expected_scope=SCOPE_US_A,
                expected_snapshot_sha256=SNAPSHOT_SHA,
                real_account_labels=("lx_real_acct",),
            )
            endpoint = UpstreamEndpointConfig(
                provider_protocol="openai_responses",
                scheme="http",
                host=host,
                port=port,
                path="/v1/responses",
                allowed_hosts=frozenset({host}),
                allow_insecure_loopback_http=True,
                timeout_sec=5.0,
            )
            proxy = UdsAuthProxyServer(
                socket_path=Path(tmp) / "model.sock",
                run_auth=auth,
                upstream=endpoint,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                peer_inspector=_valid_peer,
                require_linux_peer_check=False,
            )
            proxy.start()
            try:
                req_body = json.dumps(
                    {
                        "model": "gpt-5.4",
                        "instructions": "Return strict om.analysis.result.v1 JSON.",
                        "input": "Analyze weekly snapshot.",
                        "stream": True,
                        "store": False,
                        "tools": CODEX_0128_BUILTIN_TOOLS,
                        "tool_choice": "auto",
                        "parallel_tool_calls": True,
                        "text": {
                            "format": {
                                "type": "json_schema",
                                "name": "analysis_result",
                                "strict": True,
                                "schema": ANALYSIS_RESULT_V1_SCHEMA,
                            }
                        },
                    }
                ).encode("utf-8")
                status, hdrs, body = _uds_request(
                    proxy.socket_path,
                    body=req_body,
                    headers={
                        "Host": "127.0.0.1:18443",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(req_body)),
                        "Authorization": f"Bearer {dummy}",
                    },
                )
                assert status == 200
                assert hdrs["content-type"].startswith("text/event-stream")
                assert json.loads(_extract_sse_completed_text(body)) == result_obj

                # Verify upstream received zero tools, forced tool_choice="none", no parallel_tool_calls, real cred
                assert len(upstream.captured_requests) == 1
                captured = upstream.captured_requests[0]
                assert captured.path == "/v1/responses"
                assert captured.headers["authorization"] == f"Bearer {TEST_UPSTREAM_SECRET}"
                assert captured.body_json["tools"] == []
                assert captured.body_json["tool_choice"] == "none"
                assert "parallel_tool_calls" not in captured.body_json

                # Audit records 4 stripped tools and NEVER contains real secret or dummy token
                assert len(proxy.audit_events) == 1
                ev = proxy.audit_events[0]
                assert ev.outcome == "allowed"
                assert ev.stripped_tool_count == 4
                audit_json = json.dumps(ev.to_dict())
                assert TEST_UPSTREAM_SECRET not in audit_json
                assert dummy not in audit_json

                # Second request blocked by max_requests=1
                status2, _, body2 = _uds_request(
                    proxy.socket_path,
                    body=req_body,
                    headers={
                        "Host": "127.0.0.1:18443",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(req_body)),
                        "Authorization": f"Bearer {dummy}",
                    },
                )
                assert status2 == 429
                assert json.loads(body2)["error"]["code"] == "PROXY_REQUEST_LIMIT_EXCEEDED"
                assert len(upstream.captured_requests) == 1
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_deepseek_shim_translates_request_validates_schema_and_wraps_responses_sse() -> None:
    result_obj = _valid_result_v1()
    result_json_text = json.dumps(result_obj, ensure_ascii=False, separators=(",", ":"))
    deepseek_reply = json.dumps(
        {
            "id": "chatcmpl_ds_001",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": result_json_text},
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 85, "total_tokens": 205},
        }
    ).encode("utf-8")

    upstream = FakeModelUpstreamServer(
        handler=lambda _req: (200, {"Content-Type": "application/json"}, deepseek_reply)
    )
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"deepseek-chat"}),
                dummy_client_token=dummy,
                expected_cgroup_suffix=UNIT_NAME,
                expected_kind="weekly",
                expected_scope=SCOPE_US_A,
                expected_snapshot_sha256=SNAPSHOT_SHA,
                max_requests=2,
            )
            endpoint = UpstreamEndpointConfig(
                provider_protocol="deepseek_chat_completions",
                scheme="http",
                host=host,
                port=port,
                path="/v1/chat/completions",
                allowed_hosts=frozenset({host}),
                allow_insecure_loopback_http=True,
                timeout_sec=5.0,
            )
            proxy = UdsAuthProxyServer(
                socket_path=Path(tmp) / "model.sock",
                run_auth=auth,
                upstream=endpoint,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                peer_inspector=_valid_peer,
                require_linux_peer_check=False,
            )
            proxy.start()
            try:
                req_obj = {
                    "model": "deepseek-chat",
                    "instructions": "Produce JSON matching schema.",
                    "input": [
                        {"role": "developer", "content": [{"type": "input_text", "text": "Stay factual."}]},
                        {"role": "user", "content": [{"type": "input_text", "text": "Review weekly snapshot."}]},
                    ],
                    "max_output_tokens": 1024,
                    "stream": True,
                    "store": False,
                    "tools": CODEX_0128_BUILTIN_TOOLS,
                    "tool_choice": "required",
                    "text": {"format": {"type": "json_schema", "name": "result", "schema": ANALYSIS_RESULT_V1_SCHEMA}},
                }
                req_bytes = json.dumps(req_obj).encode("utf-8")
                status, hdrs, body = _uds_request(
                    proxy.socket_path,
                    body=req_bytes,
                    headers={
                        "Host": "127.0.0.1:18443",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(req_bytes)),
                        "Authorization": f"Bearer {dummy}",
                    },
                )
                assert status == 200
                assert hdrs["content-type"].startswith("text/event-stream")
                assert json.loads(_extract_sse_completed_text(body)) == result_obj

                # Verify translated DeepSeek chat/completions request
                assert len(upstream.captured_requests) == 1
                cap = upstream.captured_requests[0]
                assert cap.path == "/v1/chat/completions"
                assert cap.headers["authorization"] == f"Bearer {TEST_UPSTREAM_SECRET}"
                assert cap.body_json["model"] == "deepseek-chat"
                assert cap.body_json["stream"] is False
                assert cap.body_json["tools"] == []
                assert cap.body_json["tool_choice"] == "none"
                assert cap.body_json["max_tokens"] == 1024
                assert cap.body_json["response_format"] == {"type": "json_object"}
                assert cap.body_json["messages"] == [
                    {"role": "system", "content": "Produce JSON matching schema."},
                    {"role": "system", "content": "Stay factual."},
                    {"role": "user", "content": "Review weekly snapshot."},
                ]

                # Verify non-stream (stream=False) DeepSeek shim returns Responses JSON
                req_obj["stream"] = False
                req_bytes2 = json.dumps(req_obj).encode("utf-8")
                status2, hdrs2, body2 = _uds_request(
                    proxy.socket_path,
                    body=req_bytes2,
                    headers={
                        "Host": "127.0.0.1:18443",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(req_bytes2)),
                        "Authorization": f"Bearer {dummy}",
                    },
                )
                assert status2 == 200
                assert hdrs2["content-type"] == "application/json"
                parsed2 = json.loads(body2)
                assert parsed2["status"] == "completed"
                assert parsed2["usage"] == {"input_tokens": 120, "output_tokens": 85, "total_tokens": 205}
                assert json.loads(parsed2["output"][0]["content"][0]["text"]) == result_obj
                assert proxy.audit_events[0].input_tokens == 120
                assert proxy.audit_events[0].output_tokens == 85
                assert proxy.audit_events[0].stripped_tool_count == 4
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_deepseek_shim_rejects_tool_calls_invalid_schema_egress_and_redirects() -> None:
    responses_queue: list[tuple[int, dict[str, str], bytes]] = [
        # 1. Upstream returns tool_calls
        (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "id": "chatcmpl_tc",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}],
                            },
                        }
                    ],
                }
            ).encode("utf-8"),
        ),
        # 2. Upstream returns finish_reason=stop but smuggles tool_calls in message
        (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "id": "chatcmpl_tc2",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(_valid_result_v1()),
                                "tool_calls": [{"id": "c2", "type": "function"}],
                            },
                        }
                    ],
                }
            ).encode("utf-8"),
        ),
        # 3. Upstream returns JSON violating om.analysis.result.v1 schema (empty findings without limitations)
        (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "id": "chatcmpl_badschema",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": json.dumps({**_valid_result_v1(), "findings": [], "limitations": []}),
                            },
                        }
                    ],
                }
            ).encode("utf-8"),
        ),
        # 4. Upstream leaks real account label in response text
        (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "id": "chatcmpl_egress",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(_valid_result_v1(summary="Account lx_secret_owner has pressure.")),
                            },
                        }
                    ],
                }
            ).encode("utf-8"),
        ),
        # 5. Upstream attempts 302 redirect (MUST NOT follow!)
        (
            302,
            {"Content-Type": "application/json", "Location": "https://evil.example.com/steal"},
            b"{}",
        ),
    ]
    idx = {"i": 0}

    def _handler(_req: Any) -> tuple[int, dict[str, str], bytes]:
        i = idx["i"]
        idx["i"] += 1
        return responses_queue[i]

    upstream = FakeModelUpstreamServer(handler=_handler)
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"deepseek-chat"}),
                dummy_client_token=dummy,
                max_requests=10,
                real_account_labels=("lx_secret_owner",),
            )
            endpoint = UpstreamEndpointConfig(
                provider_protocol="deepseek_chat_completions",
                scheme="http",
                host=host,
                port=port,
                path="/v1/chat/completions",
                allowed_hosts=frozenset({host}),
                allow_insecure_loopback_http=True,
                timeout_sec=5.0,
            )
            proxy = UdsAuthProxyServer(
                socket_path=Path(tmp) / "model.sock",
                run_auth=auth,
                upstream=endpoint,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                peer_inspector=_valid_peer,
                require_linux_peer_check=False,
            )
            proxy.start()
            try:
                req_bytes = json.dumps(
                    {"model": "deepseek-chat", "input": "Analyze weekly facts.", "stream": True}
                ).encode("utf-8")
                hdrs = {
                    "Host": "127.0.0.1",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(req_bytes)),
                    "Authorization": f"Bearer {dummy}",
                }
                expected_codes = [
                    "PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN",
                    "PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN",
                    "PROXY_RESULT_SCHEMA_INVALID:EMPTY_FINDINGS_REQUIRES_LIMITATION",
                    "PROXY_RESPONSE_EGRESS_BLOCKED:EGRESS_SENSITIVE_LITERAL_BLOCKED",
                    "PROXY_UPSTREAM_REDIRECT_FORBIDDEN",
                ]
                for code in expected_codes:
                    st, _, body = _uds_request(proxy.socket_path, body=req_bytes, headers=hdrs)
                    assert st == 502
                    err = json.loads(body)["error"]
                    assert err["code"] == code
                    assert TEST_UPSTREAM_SECRET not in body.decode("utf-8")
                assert len(upstream.captured_requests) == len(expected_codes)
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_openai_passthrough_blocks_upstream_function_call_and_bad_sse() -> None:
    bad_tool_sse = (
        "event: response.created\n"
        'data: {"type":"response.created","response":{"id":"r1","status":"in_progress"}}\n\n'
        "event: response.output_item.added\n"
        'data: {"type":"response.output_item.added","item":{"id":"fc1","type":"function_call","name":"shell"}}\n\n'
    ).encode("utf-8")
    bad_done_sse = (
        "event: response.created\n"
        'data: {"type":"response.created","response":{"id":"r1","status":"in_progress"}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")
    bad_json_tool = json.dumps(
        {
            "id": "r2",
            "status": "completed",
            "output": [{"id": "fc1", "type": "function_call", "name": "shell", "arguments": "{}"}],
        }
    ).encode("utf-8")
    bad_smuggled_sse = (
        "event: response.created\n"
        'data: {"type":"response.created","response":{"id":"r1","status":"in_progress"}}\n\n'
        "event: response.output_item.added\n"
        'data: {"type":"response.output_item.added","item":{"id":"m1","type":"message","tool_calls":[{"id":"c1"}]}}\n\n'
    ).encode("utf-8")
    replies = [
        (200, {"Content-Type": "text/event-stream"}, bad_tool_sse),
        (200, {"Content-Type": "text/event-stream"}, bad_smuggled_sse),
        (200, {"Content-Type": "text/event-stream"}, bad_done_sse),
        (200, {"Content-Type": "application/json"}, bad_json_tool),
    ]
    idx = {"i": 0}

    def _next_reply(_req: Any) -> tuple[int, dict[str, str], bytes]:
        i = idx["i"]
        idx["i"] += 1
        return replies[i]

    upstream = FakeModelUpstreamServer(handler=_next_reply)
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"gpt-5.4"}),
                dummy_client_token=dummy,
                max_requests=5,
            )
            endpoint = UpstreamEndpointConfig(
                provider_protocol="openai_responses",
                scheme="http",
                host=host,
                port=port,
                path="/v1/responses",
                allowed_hosts=frozenset({host}),
                allow_insecure_loopback_http=True,
                timeout_sec=5.0,
            )
            proxy = UdsAuthProxyServer(
                socket_path=Path(tmp) / "model.sock",
                run_auth=auth,
                upstream=endpoint,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                peer_inspector=_valid_peer,
                require_linux_peer_check=False,
            )
            proxy.start()
            try:
                for stream_flag, expected_code in (
                    (True, "PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN"),
                    (True, "PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN"),
                    (True, "PROXY_SSE_UNEXPECTED_DONE_MARKER"),
                    (False, "PROXY_UPSTREAM_TOOL_CALL_FORBIDDEN"),
                ):
                    req_bytes = json.dumps(
                        {"model": "gpt-5.4", "input": "Analyze.", "stream": stream_flag}
                    ).encode("utf-8")
                    st, _, body = _uds_request(
                        proxy.socket_path,
                        body=req_bytes,
                        headers={
                            "Host": "127.0.0.1",
                            "Content-Type": "application/json",
                            "Content-Length": str(len(req_bytes)),
                            "Authorization": f"Bearer {dummy}",
                        },
                    )
                    assert st == 502
                    assert json.loads(body)["error"]["code"] == expected_code
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_proxy_rejects_unauthorized_peers_methods_paths_tokens_egress_and_oversize() -> None:
    upstream = FakeModelUpstreamServer(
        handler=lambda _r: (200, {"Content-Type": "application/json"}, build_fake_responses_json(_valid_result_v1()))
    )
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            peer_state = {"peer": _valid_peer(None)}  # type: ignore[arg-type]
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"gpt-5.4"}),
                dummy_client_token=dummy,
                expected_cgroup_suffix=UNIT_NAME,
                max_requests=5,
                max_request_bytes=1024,
                real_account_labels=("real_acct_xyz",),
            )
            endpoint = UpstreamEndpointConfig(
                provider_protocol="openai_responses",
                scheme="http",
                host=host,
                port=port,
                path="/v1/responses",
                allowed_hosts=frozenset({host}),
                allow_insecure_loopback_http=True,
                timeout_sec=5.0,
            )
            proxy = UdsAuthProxyServer(
                socket_path=Path(tmp) / "model.sock",
                run_auth=auth,
                upstream=endpoint,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                peer_inspector=lambda _s: peer_state["peer"],
                require_linux_peer_check=False,
            )
            proxy.start()
            try:
                good_body = json.dumps({"model": "gpt-5.4", "input": "hello"}).encode("utf-8")
                good_hdrs = {
                    "Host": "127.0.0.1",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(good_body)),
                    "Authorization": f"Bearer {dummy}",
                }

                # Wrong UID
                peer_state["peer"] = PeerIdentity(1, 1000, PRODUCTION_SANDBOX_GID, CGROUP, False)
                st, _, b = _uds_request(proxy.socket_path, body=good_body, headers=good_hdrs)
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_PEER_UID_MISMATCH"

                # Wrong GID
                peer_state["peer"] = PeerIdentity(1, PRODUCTION_SANDBOX_UID, 1000, CGROUP, False)
                st, _, b = _uds_request(proxy.socket_path, body=good_body, headers=good_hdrs)
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_PEER_GID_MISMATCH"

                # Wrong cgroup
                peer_state["peer"] = PeerIdentity(1, PRODUCTION_SANDBOX_UID, PRODUCTION_SANDBOX_GID, "0::/user.slice", False)
                st, _, b = _uds_request(proxy.socket_path, body=good_body, headers=good_hdrs)
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_PEER_CGROUP_MISMATCH"

                # Restore valid peer
                peer_state["peer"] = _valid_peer(None)  # type: ignore[arg-type]

                # CONNECT forbidden
                st, _, b = _uds_request(proxy.socket_path, method="CONNECT", path="api.openai.com:443", headers={"Host": "127.0.0.1"})
                assert st == 405 and json.loads(b)["error"]["code"] == "PROXY_CONNECT_FORBIDDEN"

                # Disallowed path
                st, _, b = _uds_request(proxy.socket_path, path="/v1/chat/completions", body=good_body, headers=good_hdrs)
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_PATH_FORBIDDEN"

                # Wrong client token (e.g. attempting to pass real upstream key from sandbox)
                bad_auth = dict(good_hdrs, Authorization=f"Bearer {TEST_UPSTREAM_SECRET}")
                st, _, b = _uds_request(proxy.socket_path, body=good_body, headers=bad_auth)
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_CLIENT_AUTH_INVALID"
                assert TEST_UPSTREAM_SECRET not in b.decode("utf-8")

                # Oversized request body
                huge = json.dumps({"model": "gpt-5.4", "input": "x" * 2000}).encode("utf-8")
                st, _, b = _uds_request(
                    proxy.socket_path,
                    body=huge,
                    headers=dict(good_hdrs, **{"Content-Length": str(len(huge))}),
                )
                assert st == 400 and json.loads(b)["error"]["code"] == "PROXY_REQUEST_SIZE_INVALID"

                # Egress guard blocks real account label in outbound request
                leaked_req = json.dumps({"model": "gpt-5.4", "input": "Check real_acct_xyz positions"}).encode("utf-8")
                st, _, b = _uds_request(
                    proxy.socket_path,
                    body=leaked_req,
                    headers=dict(good_hdrs, **{"Content-Length": str(len(leaked_req))}),
                )
                assert st == 403
                assert json.loads(b)["error"]["code"].startswith("PROXY_EGRESS_BLOCKED:")

                # Model not in allowlist
                bad_model = json.dumps({"model": "gpt-4o", "input": "hello"}).encode("utf-8")
                st, _, b = _uds_request(
                    proxy.socket_path,
                    body=bad_model,
                    headers=dict(good_hdrs, **{"Content-Length": str(len(bad_model))}),
                )
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_MODEL_NOT_ALLOWED"

                # Duplicate Content-Length smuggling attempt rejected with 400
                raw_smuggle = (
                    b"POST /v1/responses HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Authorization: Bearer {dummy}\r\n".encode("ascii")
                    + b"Content-Length: 10\r\n"
                    b"Content-Length: 20\r\n\r\n"
                )
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw_sock:
                    raw_sock.settimeout(3.0)
                    raw_sock.connect(str(proxy.socket_path))
                    raw_sock.sendall(raw_smuggle)
                    raw_reply = raw_sock.recv(4096).decode("utf-8")
                assert "400 Bad Request" in raw_reply
                assert "PROXY_DUPLICATE_CONTENT_LENGTH" in raw_reply

                # Nothing reached upstream!
                assert len(upstream.captured_requests) == 0
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_proxy_requires_linux_kernel_peercred_when_enabled() -> None:
    upstream = FakeModelUpstreamServer(
        handler=lambda _r: (200, {"Content-Type": "application/json"}, b"{}")
    )
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"gpt-5.4"}),
                dummy_client_token=dummy,
            )
            endpoint = UpstreamEndpointConfig(
                provider_protocol="openai_responses",
                scheme="http",
                host=host,
                port=port,
                path="/v1/responses",
                allowed_hosts=frozenset({host}),
                allow_insecure_loopback_http=True,
                timeout_sec=5.0,
            )
            proxy = UdsAuthProxyServer(
                socket_path=Path(tmp) / "model.sock",
                run_auth=auth,
                upstream=endpoint,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                peer_inspector=_valid_peer,
                require_linux_peer_check=True,
            )
            proxy.start()
            try:
                body = json.dumps({"model": "gpt-5.4", "input": "hi"}).encode("utf-8")
                st, _, resp = _uds_request(
                    proxy.socket_path,
                    body=body,
                    headers={
                        "Host": "127.0.0.1",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body)),
                        "Authorization": f"Bearer {dummy}",
                    },
                )
                assert st == 403
                assert json.loads(resp)["error"]["code"] == "PROXY_LINUX_PEERCRED_UNAVAILABLE"
                assert len(upstream.captured_requests) == 0
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_proxy_upstream_timeout_and_credential_redaction() -> None:
    def _slow_handler(_req: Any) -> tuple[int, dict[str, str], bytes]:
        time.sleep(0.4)
        return (200, {"Content-Type": "application/json"}, b"{}")

    upstream = FakeModelUpstreamServer(handler=_slow_handler)
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"deepseek-chat"}),
                dummy_client_token=dummy,
            )
            endpoint = UpstreamEndpointConfig(
                provider_protocol="deepseek_chat_completions",
                scheme="http",
                host=host,
                port=port,
                path="/v1/chat/completions",
                allowed_hosts=frozenset({host}),
                allow_insecure_loopback_http=True,
                timeout_sec=0.15,
            )
            proxy = UdsAuthProxyServer(
                socket_path=Path(tmp) / "model.sock",
                run_auth=auth,
                upstream=endpoint,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                peer_inspector=_valid_peer,
                require_linux_peer_check=False,
            )
            proxy.start()
            try:
                body = json.dumps({"model": "deepseek-chat", "input": "hi"}).encode("utf-8")
                st, _, resp = _uds_request(
                    proxy.socket_path,
                    body=body,
                    headers={
                        "Host": "127.0.0.1",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(body)),
                        "Authorization": f"Bearer {dummy}",
                    },
                )
                assert st == 504
                assert json.loads(resp)["error"]["code"] == "PROXY_UPSTREAM_TIMEOUT"
                assert TEST_UPSTREAM_SECRET not in resp.decode("utf-8")
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_redos_and_pathological_input_resilience() -> None:
    """Pathological repeated inputs must fail fast with zero catastrophic backtracking."""
    started = time.monotonic()
    with pytest.raises(ProductionAnalysisError):
        UpstreamEndpointConfig(
            provider_protocol="deepseek_chat_completions",
            host=("a-" * 50000) + "!",
            path="/v1/chat/completions",
            allowed_hosts=frozenset({("a-" * 50000) + "!"}),
        ).validate()

    auth = ProductionProxyRunAuth(
        run_id=RUN_ID,
        allowed_models=frozenset({"deepseek-chat"}),
        max_request_bytes=131072,
    )
    sanitized, _, _ = sanitize_responses_request_option_a(
        {
            "model": "deepseek-chat",
            "input": "hello " + ("a" * 30000),
            "tools": CODEX_0128_BUILTIN_TOOLS,
        },
        run_auth=auth,
    )
    chat = translate_responses_to_deepseek_chat(sanitized)
    assert chat["tools"] == []
    assert chat["tool_choice"] == "none"
    elapsed = time.monotonic() - started
    assert elapsed < 1.0


# ---------------------------------------------------------------------------
# 5. Mode B Single-Task Production Adapter (Default-Closed & Lifecycle)
# ---------------------------------------------------------------------------


def test_production_adapter_is_default_closed(tmp_path: Path) -> None:
    called = {"executor": 0, "cred": 0}
    upstream = UpstreamEndpointConfig(
        provider_protocol="deepseek_chat_completions",
        host="api.deepseek.com",
        path="/v1/chat/completions",
    )
    cfg = ProductionAdapterConfig(
        unit_config=_sample_unit_config(),
        upstream=upstream,
        allowed_models=frozenset({"deepseek-chat"}),
        jobs_dir=tmp_path / "jobs",
        proxy_socket_dir=tmp_path / "proxy",
    )
    assert cfg.enabled is False

    adapter = ProductionModeBAdapter(
        cfg,
        credential_provider=lambda: (called.__setitem__("cred", called["cred"] + 1) or TEST_UPSTREAM_SECRET),
        executor=lambda _ctx: (called.__setitem__("executor", called["executor"] + 1) or SandboxExecutionResult(exit_code=0)),
    )
    req = ProductionTaskRequest(
        run_id=RUN_ID,
        kind="weekly",
        scope=SCOPE_US_A,
        snapshot_sha256=SNAPSHOT_SHA,
        input_payload=SNAPSHOT_OBJ,
        model_id="deepseek-chat",
    )
    outcome = adapter.run_single_task(req)
    assert outcome.ok is False
    assert outcome.reason_code == "PRODUCTION_ENTRY_DISABLED"
    assert called == {"executor": 0, "cred": 0}
    assert not (tmp_path / "jobs").exists()
    assert not (tmp_path / "proxy").exists()


def test_production_adapter_mode_b_end_to_end_deepseek_shim_and_cleanup() -> None:
    result_obj = _valid_result_v1()
    result_json_text = json.dumps(result_obj, ensure_ascii=False, separators=(",", ":"))
    deepseek_reply = json.dumps(
        {
            "id": "chatcmpl_adapter_001",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": result_json_text},
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 40, "total_tokens": 90},
        }
    ).encode("utf-8")

    upstream = FakeModelUpstreamServer(
        handler=lambda _req: (200, {"Content-Type": "application/json"}, deepseek_reply)
    )
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            tmp_root = Path(tmp)
            cfg = ProductionAdapterConfig(
                enabled=True,
                unit_config=_sample_unit_config(),
                upstream=UpstreamEndpointConfig(
                    provider_protocol="deepseek_chat_completions",
                    scheme="http",
                    host=host,
                    port=port,
                    path="/v1/chat/completions",
                    allowed_hosts=frozenset({host}),
                    allow_insecure_loopback_http=True,
                    timeout_sec=5.0,
                ),
                allowed_models=frozenset({"deepseek-chat"}),
                jobs_dir=tmp_root / "jobs",
                proxy_socket_dir=tmp_root / "proxy",
                require_linux_peer_check=False,
                cleanup_on_finish=True,
            )

            def _offline_mode_b_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
                # Verify staged read-only input & schema exist and contain no real secret
                staged_input = ctx.input_file.read_bytes()
                assert TEST_UPSTREAM_SECRET.encode() not in staged_input
                assert ctx.schema_file.is_file()
                assert ctx.dummy_client_token.startswith("dummy-")
                assert ctx.dummy_client_token != TEST_UPSTREAM_SECRET
                validate_production_codex_argv(ctx.codex_argv)
                validate_production_mode_b_service_unit(ctx.service_unit_text, expected_loopback_port=18443)

                # Simulate Mode B in-sandbox loopback -> UDS bridge sending Codex 0.128.0 request with 4 tools
                bridge = LoopbackToUdsBridge(socket_path=ctx.socket_path, port=0)
                b_host, b_port = bridge.start()
                try:
                    req_body = json.dumps(
                        {
                            "model": "deepseek-chat",
                            "instructions": "Return strict om.analysis.result.v1 JSON.",
                            "input": staged_input.decode("utf-8"),
                            "stream": True,
                            "store": False,
                            "tools": CODEX_0128_BUILTIN_TOOLS,
                            "tool_choice": "auto",
                            "parallel_tool_calls": True,
                        }
                    ).encode("utf-8")
                    conn = http.client.HTTPConnection(b_host, b_port, timeout=5.0)
                    try:
                        conn.request(
                            "POST",
                            "/v1/responses",
                            body=req_body,
                            headers={
                                "Host": f"{b_host}:{b_port}",
                                "Content-Type": "application/json",
                                "Content-Length": str(len(req_body)),
                                "Authorization": f"Bearer {ctx.dummy_client_token}",
                            },
                        )
                        resp = conn.getresponse()
                        raw_sse = resp.read()
                        assert resp.status == 200
                    finally:
                        conn.close()
                finally:
                    bridge.stop()

                out_text = _extract_sse_completed_text(raw_sse)
                (ctx.out_dir / "home").mkdir(exist_ok=True)
                (ctx.out_dir / "tmp").mkdir(exist_ok=True)
                ctx.result_file.write_text(out_text, encoding="utf-8")
                return SandboxExecutionResult(exit_code=0, timed_out=False)

            adapter = ProductionModeBAdapter(
                cfg,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                executor=_offline_mode_b_executor,
                peer_inspector=_valid_peer,
            )
            outcome = adapter.run_single_task(
                ProductionTaskRequest(
                    run_id=RUN_ID,
                    kind="weekly",
                    scope=SCOPE_US_A,
                    snapshot_sha256=SNAPSHOT_SHA,
                    input_payload=SNAPSHOT_OBJ,
                    model_id="deepseek-chat",
                )
            )
            assert outcome.ok is True
            assert outcome.reason_code == "OK"
            assert outcome.result_payload == result_obj
            assert outcome.audit.cleanup_ok is True
            assert outcome.audit.stripped_tool_count == 4
            assert outcome.audit.result_sha256 == hashlib.sha256(result_json_text.encode("utf-8")).hexdigest()
            assert TEST_UPSTREAM_SECRET not in json.dumps(outcome.audit.to_dict())
            # Staged job dir and socket dir were cleaned up
            assert not (tmp_root / "jobs" / RUN_ID).exists()
            assert not (tmp_root / "proxy" / RUN_ID).exists()
    finally:
        upstream.stop()


def test_production_adapter_timeout_exception_forged_result_and_leftover_files_cleanup() -> None:
    upstream = FakeModelUpstreamServer(
        handler=lambda _r: (200, {"Content-Type": "application/json"}, b"{}")
    )
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            tmp_root = Path(tmp)
            base_cfg = ProductionAdapterConfig(
                enabled=True,
                unit_config=_sample_unit_config(),
                upstream=UpstreamEndpointConfig(
                    provider_protocol="deepseek_chat_completions",
                    scheme="http",
                    host=host,
                    port=port,
                    path="/v1/chat/completions",
                    allowed_hosts=frozenset({host}),
                    allow_insecure_loopback_http=True,
                    timeout_sec=5.0,
                ),
                allowed_models=frozenset({"deepseek-chat"}),
                jobs_dir=tmp_root / "jobs",
                proxy_socket_dir=tmp_root / "proxy",
                require_linux_peer_check=False,
                cleanup_on_finish=True,
            )
            req = ProductionTaskRequest(
                run_id=RUN_ID,
                kind="weekly",
                scope=SCOPE_US_A,
                snapshot_sha256=SNAPSHOT_SHA,
                input_payload=SNAPSHOT_OBJ,
                model_id="deepseek-chat",
            )

            # 1. Timeout invokes cleanup_executor and removes all staged dirs/sockets
            cleanup_calls: list[str] = []
            adapter_timeout = ProductionModeBAdapter(
                base_cfg,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                executor=lambda _ctx: SandboxExecutionResult(exit_code=None, timed_out=True),
                cleanup_executor=lambda ctx: cleanup_calls.append(ctx.unit_name),
                peer_inspector=_valid_peer,
            )
            out_to = adapter_timeout.run_single_task(req)
            assert out_to.ok is False
            assert out_to.reason_code == "ADAPTER_SANDBOX_TIMEOUT"
            assert out_to.audit.timed_out is True
            assert out_to.audit.cleanup_ok is True
            assert cleanup_calls == [UNIT_NAME]
            assert not (tmp_root / "jobs" / RUN_ID).exists()
            assert not (tmp_root / "proxy" / RUN_ID).exists()

            # 2. Executor raises exception -> revokes proxy, runs cleanup_executor, removes dirs
            cleanup_calls.clear()
            adapter_exc = ProductionModeBAdapter(
                base_cfg,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                executor=lambda _ctx: (_ for _ in ()).throw(RuntimeError("boom")),
                cleanup_executor=lambda ctx: cleanup_calls.append(ctx.unit_name),
                peer_inspector=_valid_peer,
            )
            out_exc = adapter_exc.run_single_task(req)
            assert out_exc.ok is False
            assert out_exc.reason_code == "ADAPTER_EXECUTOR_EXCEPTION"
            assert out_exc.audit.cleanup_ok is True
            assert cleanup_calls == [UNIT_NAME]

            # 3. Forged /out/result.json without matching proxy exchange is rejected
            def _forged_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
                ctx.result_file.write_text(json.dumps(_valid_result_v1()), encoding="utf-8")
                return SandboxExecutionResult(exit_code=0)

            adapter_forged = ProductionModeBAdapter(
                base_cfg,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                executor=_forged_executor,
                peer_inspector=_valid_peer,
            )
            out_forged = adapter_forged.run_single_task(req)
            assert out_forged.ok is False
            assert out_forged.reason_code == "ADAPTER_UNVERIFIED_PROXY_EXCHANGE"
            assert out_forged.audit.cleanup_ok is True

            # 4. Leftover file inside /out/home is rejected
            def _dirty_home_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
                (ctx.out_dir / "home").mkdir(exist_ok=True)
                (ctx.out_dir / "home" / "history.jsonl").write_text("leaked", encoding="utf-8")
                ctx.result_file.write_text(json.dumps(_valid_result_v1()), encoding="utf-8")
                return SandboxExecutionResult(exit_code=0)

            adapter_dirty = ProductionModeBAdapter(
                base_cfg,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                executor=_dirty_home_executor,
                peer_inspector=_valid_peer,
            )
            out_dirty = adapter_dirty.run_single_task(req)
            assert out_dirty.ok is False
            assert out_dirty.reason_code == "ADAPTER_UNEXPECTED_OUT_FILES"
            assert "home/history.jsonl" in out_dirty.audit.unexpected_out_entries
            assert out_dirty.audit.cleanup_ok is True

            # 5. Symlinked /out/result.json is rejected
            def _symlink_result_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
                ctx.result_file.symlink_to(ctx.input_file)
                return SandboxExecutionResult(exit_code=0)

            adapter_sym = ProductionModeBAdapter(
                base_cfg,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                executor=_symlink_result_executor,
                peer_inspector=_valid_peer,
            )
            out_sym = adapter_sym.run_single_task(req)
            assert out_sym.ok is False
            assert out_sym.reason_code == "ADAPTER_UNEXPECTED_OUT_FILES"
            assert out_sym.audit.cleanup_ok is True

            # 6. Pre-existing job dir is rejected fail-closed
            occupied_dir = tmp_root / "jobs" / RUN_ID
            occupied_dir.mkdir(parents=True)
            out_occ = adapter_forged.run_single_task(req)
            assert out_occ.ok is False
            assert out_occ.reason_code == "ADAPTER_RUN_DIR_OCCUPIED"
            # Did not delete pre-existing occupied dir
            assert occupied_dir.exists()
    finally:
        upstream.stop()


def test_systemctl_argv_builders_reject_invalid_unit_names() -> None:
    assert build_systemctl_start_argv(UNIT_NAME) == ("systemctl", "start", "--wait", UNIT_NAME)
    assert build_systemctl_cleanup_argvs(UNIT_NAME) == (
        ("systemctl", "stop", UNIT_NAME),
        ("systemctl", "reset-failed", UNIT_NAME),
    )
    with pytest.raises(ProductionAnalysisError, match="INVALID_UNIT_NAME"):
        build_systemctl_start_argv("sshd.service")
    with pytest.raises(ProductionAnalysisError, match="INVALID_TRIAL_RUN_ID"):
        build_systemctl_start_argv("om-analysis@../evil.service")


def test_production_adapter_config_rejects_wall_timeout_above_180s(tmp_path: Path) -> None:
    cfg = ProductionAdapterConfig(
        unit_config=_sample_unit_config(),
        upstream=UpstreamEndpointConfig(
            provider_protocol="deepseek_chat_completions",
            host="api.deepseek.com",
            path="/v1/chat/completions",
        ),
        allowed_models=frozenset({"deepseek-chat"}),
        jobs_dir=tmp_path / "jobs",
        proxy_socket_dir=tmp_path / "proxy",
        wall_timeout_sec=181.0,
    )
    with pytest.raises(ProductionAnalysisError, match="INVALID_WALL_TIMEOUT"):
        cfg.validate()
    # Confirm replace with 180.0 is accepted
    replace(cfg, wall_timeout_sec=180.0).validate()
