"""Phase 1b-1 offline tests: 1b-0 verified baseline, protocol-only UDS proxy, DeepSeek shim, and Mode B adapter.

All tests run 100% offline with local loopback mock upstreams, synthetic data, and temporary directories
under /tmp. No network calls, no real credentials, no ECS access.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import http.client
import json
from pathlib import Path
import socket
import stat
import sys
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
    PRODUCTION_DEFAULT_ENTRYPOINT,
    PRODUCTION_DEFAULT_JOBS_HOST_ROOT,
    PRODUCTION_DEFAULT_ROOT_IMAGE,
    PRODUCTION_DEFAULT_ROOT_IMAGE_OPTIONS,
    PRODUCTION_DENIED_SYSCALL_GROUPS,
    PRODUCTION_MODE_B_UNIT_TEMPLATE_DEFAULT,
    PRODUCTION_RUNTIME_MAX_SEC,
    PRODUCTION_SANDBOX_GID,
    PRODUCTION_SANDBOX_SOCKET_PATH,
    PRODUCTION_SANDBOX_UID,
    PRODUCTION_SYSCALL_ALLOW_SPEC,
    PRODUCTION_SYSCALL_DENY_SPEC,
    ProductionAnalysisError,
    ProductionModeBUnitConfig,
    SandboxResourceLimits,
    build_production_codex_argv,
    format_mode_b_unit_name,
    render_production_mode_b_service_unit,
    validate_mode_b_unit_template,
    validate_production_codex_argv,
    validate_production_mode_b_service_unit,
    verify_pinned_codex_binary_file,
)
from tests.analysis_test_helpers import (
    FakeModelUpstreamServer,
    LoopbackToUdsBridge,
    _UnixHTTPConnection,
    build_fake_responses_json,
    build_fake_responses_sse,
)
from src.application.analysis.uds_auth_proxy import (
    ProductionProxyRunAuth,
    UdsAuthProxyServer,
    UpstreamEndpointConfig,
    _PinnedPublicHTTPSConnection,
    generate_one_time_dummy_token,
    translate_deepseek_chat_response_bytes,
    translate_responses_to_deepseek_chat,
)


RUN_ID = "0123456789abcdef0123456789abcdef"
UNIT_NAME = f"om-analysis-modeb@{RUN_ID}.service"
TEST_UPSTREAM_SECRET = "host-only-upstream-token-never-in-sandbox"
SCOPE_US_A = {
    "account_alias": "account_a",
    "market": "US",
    "as_of": "2026-12-14T00:00:00Z",
    "schema_version": SNAPSHOT_SCHEMA_VERSION,
}
SNAPSHOT_OBJ = {"scope": SCOPE_US_A, "facts": {"f_aapl_put_reject": 4}}
SNAPSHOT_SHA = canonical_json_sha256(SNAPSHOT_OBJ)

CODEX_0128_MIXED_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "exec_command",
        "description": "Execute read-only command inside sandbox",
        "parameters": {
            "type": "object",
            "properties": {"cmd": {"type": "string"}},
            "required": ["cmd"],
        },
        "strict": False,
    },
    {
        "type": "custom",
        "name": "apply_patch",
        "description": "Apply patch to files",
        "format": {"type": "grammar", "syntax": "lark", "definition": "start: 'ok'"},
    },
    {"type": "web_search"},
    {"type": "view_image"},
    {
        "type": "function",
        "name": "read_snapshot",
        "description": "Read staged snapshot file",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
        },
    },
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
            pass
        resp = conn.getresponse()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return int(resp.status), resp_headers, resp.read()
    finally:
        conn.close()


def _recv_until_eof(sock: socket.socket, *, timeout_sec: float = 5.0) -> bytes:
    """Read a raw socket response completely until peer closes the connection."""
    sock.settimeout(timeout_sec)
    chunks: list[bytes] = []
    while True:
        data = sock.recv(4096)
        if not data:
            break
        chunks.append(data)
    return b"".join(chunks)


def _parse_sse_events(sse_bytes: bytes) -> list[tuple[str | None, dict[str, Any]]]:
    text = sse_bytes.decode("utf-8")
    blocks = [b for b in text.split("\n\n") if b.strip()]
    parsed: list[tuple[str | None, dict[str, Any]]] = []
    for block in blocks:
        ev_name: str | None = None
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event: "):
                ev_name = line[len("event: ") :]
            elif line.startswith("data: "):
                data_lines.append(line[len("data: ") :])
        if data_lines:
            parsed.append((ev_name, json.loads("\n".join(data_lines))))
    return parsed


def _extract_sse_completed_response(sse_bytes: bytes) -> dict[str, Any]:
    for _ev_name, obj in _parse_sse_events(sse_bytes):
        if obj.get("type") == "response.completed":
            return dict(obj["response"])
    raise AssertionError("missing response.completed frame")


def _extract_sse_completed_text(sse_bytes: bytes) -> str:
    resp = _extract_sse_completed_response(sse_bytes)
    for item in resp["output"]:
        if item.get("type") == "message":
            return str(item["content"][0]["text"])
    raise AssertionError("missing message item in response.completed")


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
    assert PRODUCTION_ENTRY_ENABLED_DEFAULT is True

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
    elf_x86 = bytearray(128)
    elf_x86[0:6] = b"\x7fELF\x02\x01"
    elf_x86[18:20] = (62).to_bytes(2, "little")
    bin_path = tmp_path / "codex-x86_64"
    bin_path.write_bytes(bytes(elf_x86))
    expected_sha = hashlib.sha256(bytes(elf_x86)).hexdigest()

    assert verify_pinned_codex_binary_file(bin_path, expected_sha256=expected_sha) == expected_sha

    with pytest.raises(ProductionAnalysisError, match="RUNNER_BINARY_SHA256_MISMATCH"):
        verify_pinned_codex_binary_file(bin_path, expected_sha256="0" * 64)

    elf_arm = bytearray(elf_x86)
    elf_arm[18:20] = (183).to_bytes(2, "little")
    arm_path = tmp_path / "codex-arm64"
    arm_path.write_bytes(bytes(elf_arm))
    with pytest.raises(ProductionAnalysisError, match="RUNNER_BINARY_ARCH_MISMATCH"):
        verify_pinned_codex_binary_file(arm_path, expected_sha256=hashlib.sha256(bytes(elf_arm)).hexdigest())

    link_path = tmp_path / "codex-link"
    link_path.symlink_to(bin_path)
    with pytest.raises(ProductionAnalysisError, match="SYMLINK_REJECTED"):
        verify_pinned_codex_binary_file(link_path, expected_sha256=expected_sha)


# ---------------------------------------------------------------------------
# 2. Mode B Production Systemd Template Rendering & Validation
# ---------------------------------------------------------------------------


def test_render_and_validate_production_mode_b_unit() -> None:
    cfg = _sample_unit_config()
    assert cfg.unit_template == PRODUCTION_MODE_B_UNIT_TEMPLATE_DEFAULT == "om-analysis-modeb@%i.service"
    assert cfg.root_image == PRODUCTION_DEFAULT_ROOT_IMAGE == "/var/lib/om-analysis/worker.squashfs"
    assert cfg.root_image_options == PRODUCTION_DEFAULT_ROOT_IMAGE_OPTIONS == "root:ro"
    assert cfg.root_directory is None
    assert cfg.jobs_host_root == PRODUCTION_DEFAULT_JOBS_HOST_ROOT == "/var/lib/om-analysis/jobs"
    assert cfg.adapter_bin == PRODUCTION_DEFAULT_ENTRYPOINT == "/entry.sh"
    assert "io_uring_*" not in PRODUCTION_DENIED_SYSCALL_GROUPS
    assert {"io_uring_setup", "io_uring_enter", "io_uring_register"}.issubset(set(PRODUCTION_DENIED_SYSCALL_GROUPS))

    unit_text = render_production_mode_b_service_unit(cfg)
    svc = validate_production_mode_b_service_unit(unit_text, expected_loopback_port=18443)

    assert svc["User"] == ["999"]
    assert svc["Group"] == ["988"]
    assert svc["RootImage"] == ["/var/lib/om-analysis/worker.squashfs"]
    assert svc["RootImageOptions"] == ["root:ro"]
    assert "RootDirectory" not in svc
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
    assert "io_uring_*" not in unit_text
    assert "io_uring_setup io_uring_enter io_uring_register" in svc["SystemCallFilter"][0]
    assert len(PRODUCTION_ALLOWED_NETWORK_SYSCALLS) == 16
    assert svc["TemporaryFileSystem"] == ["/out/tmp:rw,nosuid,nodev,noexec,mode=0700,uid=999,gid=988,size=16M"]
    with pytest.raises(ProductionAnalysisError, match="UNIT_TMPFS_MISMATCH"):
        validate_production_mode_b_service_unit(
            unit_text.replace("mode=0700,uid=999,gid=988,", "")
        )
    assert svc["BindReadOnlyPaths"] == ["/var/lib/om-analysis/jobs/%i/input:/input"]
    assert svc["BindPaths"] == [
        "/var/lib/om-analysis/jobs/%i/out:/out",
        "/var/lib/om-analysis/jobs/%i/proxy:/proxy:norbind",
    ]
    assert svc["ExecStart"] == [
        f"/entry.sh --mode loopback-uds --loopback-port 18443 --input /input/request.json --output /out/result.json --socket {PRODUCTION_SANDBOX_SOCKET_PATH}"
    ]


def test_mode_b_unit_supports_root_directory_run_jobs_and_bare_entrypoint() -> None:
    cfg_dir = ProductionModeBUnitConfig(
        limits=_sample_limits(),
        root_image=None,
        root_directory="/var/lib/om-analysis/immutable-root",
        jobs_host_root="/run/om-analysis/jobs",
        adapter_bin="/entry.sh",
        pass_adapter_args=False,
        unit_template="om-analysis-canary@%i.service",
    )
    unit_text = render_production_mode_b_service_unit(cfg_dir)
    svc = validate_production_mode_b_service_unit(
        unit_text,
        expected_root_image=None,
        expected_root_directory="/var/lib/om-analysis/immutable-root",
        expected_jobs_host_root="/run/om-analysis/jobs",
        expected_adapter_bin="/entry.sh",
    )
    assert svc["RootDirectory"] == ["/var/lib/om-analysis/immutable-root"]
    assert "RootImage" not in svc
    assert svc["BindReadOnlyPaths"] == ["/run/om-analysis/jobs/%i/input:/input"]
    assert svc["BindPaths"] == [
        "/run/om-analysis/jobs/%i/out:/out",
        "/run/om-analysis/jobs/%i/proxy:/proxy:norbind",
    ]
    assert svc["ExecStart"] == ["/entry.sh"]

    cfg_custom = ProductionModeBUnitConfig(
        limits=_sample_limits(),
        adapter_bin="/usr/local/bin/om-entry.sh",
    )
    unit_custom = render_production_mode_b_service_unit(cfg_custom)
    svc_custom = validate_production_mode_b_service_unit(
        unit_custom,
        expected_loopback_port=18443,
        expected_adapter_bin="/usr/local/bin/om-entry.sh",
    )
    assert svc_custom["ExecStart"][0].startswith("/usr/local/bin/om-entry.sh --mode loopback-uds")


@pytest.mark.parametrize(
    ("needle", "replacement", "expected_code"),
    [
        (
            "io_uring_setup io_uring_enter io_uring_register",
            "io_uring_*",
            "UNIT_SYSCALL_WILDCARD_FORBIDDEN",
        ),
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
        ("RootImageOptions=root:ro", "RootImageOptions=root:rw", "UNIT_ROOT_MISMATCH"),
        ("RootImageOptions=root:ro\n", "", "UNIT_ROOT_MISMATCH"),
        (
            "BindPaths=/var/lib/om-analysis/jobs/%i/proxy:/proxy:norbind",
            "BindPaths=/var/lib/om-analysis/jobs/%i/proxy:/proxy",
            "UNIT_BIND_MISMATCH",
        ),
        (
            "BindPaths=/var/lib/om-analysis/jobs/%i/proxy:/proxy:norbind",
            "BindReadOnlyPaths=/var/lib/om-analysis/jobs/%i/proxy/model.sock:/model.sock",
            "UNIT_BIND_MISMATCH",
        ),
        ("--socket /proxy/model.sock", "--socket /model.sock", "MODE_B_EXEC_VIOLATION"),
        ("ExecStart=/entry.sh ", "ExecStart=/out/evil.sh ", "INVALID_ENTRYPOINT_PATH"),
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


def test_mode_b_unit_config_validation_rules() -> None:
    ProductionModeBUnitConfig(limits=_sample_limits(), jobs_host_root="/var/lib/om-analysis/jobs").validate()
    ProductionModeBUnitConfig(limits=_sample_limits(), jobs_host_root="/run/om-analysis/jobs").validate()

    with pytest.raises(ProductionAnalysisError, match="INVALID_JOBS_HOST_ROOT"):
        ProductionModeBUnitConfig(limits=_sample_limits(), jobs_host_root="/tmp/om-analysis/jobs").validate()
    with pytest.raises(ProductionAnalysisError, match="INVALID_SANDBOX_UID"):
        ProductionModeBUnitConfig(limits=_sample_limits(), uid=0).validate()
    with pytest.raises(ProductionAnalysisError, match="INVALID_ROOT_CONFIG"):
        ProductionModeBUnitConfig(
            limits=_sample_limits(),
            root_image="/var/lib/om-analysis/worker.squashfs",
            root_directory="/var/lib/om-analysis/immutable-root",
        ).validate()
    with pytest.raises(ProductionAnalysisError, match="INVALID_ROOT_CONFIG"):
        ProductionModeBUnitConfig(limits=_sample_limits(), root_image=None, root_directory=None).validate()
    with pytest.raises(ProductionAnalysisError, match="INVALID_ROOT_IMAGE_OPTIONS"):
        ProductionModeBUnitConfig(limits=_sample_limits(), root_image_options="root:rw").validate()
    with pytest.raises(ProductionAnalysisError, match="INVALID_ENTRYPOINT_PATH"):
        ProductionModeBUnitConfig(limits=_sample_limits(), adapter_bin="/out/payload.sh").validate()
    with pytest.raises(ProductionAnalysisError, match="INVALID_ENTRYPOINT_PATH"):
        ProductionModeBUnitConfig(limits=_sample_limits(), adapter_bin="/tmp/payload.sh").validate()
    with pytest.raises(ProductionAnalysisError, match="INVALID_UNIT_TEMPLATE"):
        ProductionModeBUnitConfig(limits=_sample_limits(), unit_template="sshd@%i.service").validate()
    assert validate_mode_b_unit_template("om-analysis-modeb@%i.service") == "om-analysis-modeb@%i.service"
    assert format_mode_b_unit_name("om-analysis-modeb@%i.service", RUN_ID) == UNIT_NAME


# ---------------------------------------------------------------------------
# 3. Upstream HTTPS Allowlist & Anti-SSRF DNS Pinning
# ---------------------------------------------------------------------------


def test_upstream_endpoint_config_enforces_https_domain_allowlist() -> None:
    UpstreamEndpointConfig(
        provider_protocol="deepseek_chat_completions",
        host="api.deepseek.com",
        path="/v1/chat/completions",
    ).validate()

    UpstreamEndpointConfig(
        provider_protocol="openai_responses",
        host="api.openai.com",
        path="/v1/responses",
    ).validate()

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
# 4. Protocol-Only UDS Proxy: OpenAI Passthrough & DeepSeek Bidirectional Shim
# ---------------------------------------------------------------------------


def test_openai_responses_passthrough_preserves_tools_instructions_and_injects_real_cred() -> None:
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
                max_requests=1,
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
            )
            proxy.start()
            try:
                custom_instructions = "You are Codex. Never visit https://. links. Return strict JSON."
                req_body = json.dumps(
                    {
                        "model": "gpt-5.4",
                        "instructions": custom_instructions,
                        "input": "Analyze weekly snapshot.",
                        "stream": True,
                        "store": False,
                        "tools": CODEX_0128_MIXED_TOOLS,
                        "tool_choice": "auto",
                        "parallel_tool_calls": True,
                        "client_metadata": {"codex_version": "0.128.0"},
                        "prompt_cache_key": "cache-0128",
                        "future_unknown_field": {"nested": True},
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
                        "originator": "codex_cli_rs",
                        "X-Arbitrary-Client-Header": "ignored-not-rejected",
                    },
                )
                assert status == 200
                assert hdrs["content-type"].startswith("text/event-stream")
                assert json.loads(_extract_sse_completed_text(body)) == result_obj

                # Upstream received intact payload + real credential, and clean headers only
                assert len(upstream.captured_requests) == 1
                captured = upstream.captured_requests[0]
                assert captured.path == "/v1/responses"
                assert captured.headers["authorization"] == f"Bearer {TEST_UPSTREAM_SECRET}"
                assert "originator" not in captured.headers
                assert "x-arbitrary-client-header" not in captured.headers
                assert captured.body_json["instructions"] == custom_instructions
                assert captured.body_json["tools"] == CODEX_0128_MIXED_TOOLS
                assert captured.body_json["tool_choice"] == "auto"
                assert captured.body_json["future_unknown_field"] == {"nested": True}

                # Audit never contains real credential or dummy token
                assert len(proxy.audit_events) == 1
                ev = proxy.audit_events[0]
                assert ev.outcome == "allowed"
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


def test_deepseek_shim_translates_codex_payload_skips_non_function_tools_and_passes_instructions() -> None:
    # 14.7 KB Codex coding instructions with literal 'https://.' pass through untouched
    codex_instructions = (
        "You are Codex, a coding agent. Do not fetch https://. URLs. "
        + ("instructions-text " * 850)
    )
    assert len(codex_instructions.encode("utf-8")) > 14700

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
                max_requests=4,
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
            )
            proxy.start()
            try:
                req_obj = {
                    "model": "deepseek-chat",
                    "instructions": codex_instructions,
                    "input": [
                        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "Stay factual."}]},
                        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Review weekly snapshot."}]},
                        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "ignored"}]},
                    ],
                    "max_output_tokens": 1024,
                    "temperature": 0.2,
                    "stream": True,
                    "store": False,
                    "tools": CODEX_0128_MIXED_TOOLS,
                    "tool_choice": "auto",
                    "parallel_tool_calls": True,
                    "client_metadata": {"codex_version": "0.128.0"},
                    "include": ["reasoning.encrypted_content"],
                    "prompt_cache_key": "cache-0128",
                    "unknown_extra_key": "silently-ignored",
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
                        "originator": "codex_cli_rs",
                        "session_id": "sess-0128",
                        "X-Anything-Else": "should-not-403",
                    },
                )
                assert status == 200, body.decode("utf-8", errors="replace")
                assert hdrs["content-type"].startswith("text/event-stream")
                assert json.loads(_extract_sse_completed_text(body)) == result_obj

                # Verify translated DeepSeek chat/completions request
                assert len(upstream.captured_requests) == 1
                cap = upstream.captured_requests[0]
                assert cap.path == "/v1/chat/completions"
                assert cap.headers["authorization"] == f"Bearer {TEST_UPSTREAM_SECRET}"
                assert "originator" not in cap.headers
                assert "x-anything-else" not in cap.headers
                assert cap.body_json["model"] == "deepseek-chat"
                assert cap.body_json["stream"] is False
                assert cap.body_json["max_tokens"] == 1024
                assert cap.body_json["temperature"] == 0.2
                assert cap.body_json["response_format"] == {"type": "json_object"}
                assert cap.body_json["messages"][0]["role"] == "system"
                assert cap.body_json["messages"][0]["content"].startswith(codex_instructions)
                assert "JSON Schema (result)" in cap.body_json["messages"][0]["content"]
                assert cap.body_json["messages"][1:] == [
                    {"role": "system", "content": "Stay factual."},
                    {"role": "user", "content": "Review weekly snapshot."},
                ]
                # Only standard type="function" tools translated; custom/web_search/view_image skipped
                assert cap.body_json["tools"] == [
                    {
                        "type": "function",
                        "function": {
                            "name": "exec_command",
                            "description": "Execute read-only command inside sandbox",
                            "parameters": {
                                "type": "object",
                                "properties": {"cmd": {"type": "string"}},
                                "required": ["cmd"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "read_snapshot",
                            "description": "Read staged snapshot file",
                            "parameters": {
                                "type": "object",
                                "properties": {"path": {"type": "string"}},
                            },
                        },
                    },
                ]
                assert cap.body_json["tool_choice"] == "auto"
                assert cap.body_json["parallel_tool_calls"] is True
                for ignored_key in ("client_metadata", "include", "prompt_cache_key", "unknown_extra_key", "store"):
                    assert ignored_key not in cap.body_json

                # When ONLY non-function Responses tools exist, omit tools & tool_choice cleanly (avoid DeepSeek 400)
                only_custom_req = {
                    "model": "deepseek-chat",
                    "input": "Hello",
                    "stream": False,
                    "tools": [
                        {"type": "custom", "name": "apply_patch"},
                        {"type": "web_search"},
                        {"type": "view_image"},
                    ],
                    "tool_choice": "required",
                    "parallel_tool_calls": True,
                }
                req_bytes2 = json.dumps(only_custom_req).encode("utf-8")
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
                cap2 = upstream.captured_requests[1]
                assert "tools" not in cap2.body_json
                assert "tool_choice" not in cap2.body_json
                assert "parallel_tool_calls" not in cap2.body_json
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_deepseek_shim_bidirectional_tool_calls_and_function_call_output_multiturn() -> None:
    """Verify full Responses <-> DeepSeek Chat Completions multi-turn tool_calls round-trip (SSE & JSON)."""
    final_result = _valid_result_v1()
    final_text = json.dumps(final_result, ensure_ascii=False, separators=(",", ":"))

    turn1_deepseek_reply = json.dumps(
        {
            "id": "chatcmpl_turn1",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "Let me inspect the staged snapshot first.",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "read_snapshot",
                                    "arguments": '{"path":"/input/request.json"}',
                                },
                            },
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {
                                    "name": "exec_command",
                                    "arguments": '{"cmd":"ls /input"}',
                                },
                            },
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125},
        }
    ).encode("utf-8")

    turn2_deepseek_reply = json.dumps(
        {
            "id": "chatcmpl_turn2",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": final_text,
                    },
                }
            ],
            "usage": {"prompt_tokens": 220, "completion_tokens": 90, "total_tokens": 310},
        }
    ).encode("utf-8")

    replies = [
        (200, {"Content-Type": "application/json"}, turn1_deepseek_reply),
        (200, {"Content-Type": "application/json"}, turn1_deepseek_reply),
        (200, {"Content-Type": "application/json"}, turn2_deepseek_reply),
    ]
    idx = {"i": 0}

    def _handler(_req: Any) -> tuple[int, dict[str, str], bytes]:
        i = idx["i"]
        idx["i"] += 1
        return replies[i]

    upstream = FakeModelUpstreamServer(handler=_handler)
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"deepseek-chat"}),
                dummy_client_token=dummy,
                max_requests=5,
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
            )
            proxy.start()
            try:
                # Turn 1 (stream=True): DeepSeek tool_calls -> Responses SSE function_call events
                t1_req = {
                    "model": "deepseek-chat",
                    "instructions": "Use tools if needed.",
                    "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Analyze snapshot."}]}],
                    "tools": CODEX_0128_MIXED_TOOLS,
                    "tool_choice": {"type": "function", "name": "read_snapshot"},
                    "stream": True,
                }
                t1_bytes = json.dumps(t1_req).encode("utf-8")
                st1, hdrs1, body1 = _uds_request(
                    proxy.socket_path,
                    body=t1_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(t1_bytes)),
                        "Authorization": f"Bearer {dummy}",
                    },
                )
                assert st1 == 200
                assert hdrs1["content-type"].startswith("text/event-stream")
                # Named function tool_choice translated to nested Chat Completions format
                assert upstream.captured_requests[0].body_json["tool_choice"] == {
                    "type": "function",
                    "function": {"name": "read_snapshot"},
                }
                events = _parse_sse_events(body1)
                ev_types = [ev_name for ev_name, _ in events]
                assert "response.output_text.delta" in ev_types
                assert "response.function_call_arguments.delta" in ev_types
                assert "response.function_call_arguments.done" in ev_types
                assert ev_types[-1] == "response.completed"

                completed1 = _extract_sse_completed_response(body1)
                assert len(completed1["output"]) == 3
                assert completed1["output"][0]["type"] == "message"
                assert completed1["output"][1] == {
                    "id": "fc_call_1",
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "read_snapshot",
                    "arguments": '{"path":"/input/request.json"}',
                    "status": "completed",
                }
                assert completed1["output"][2] == {
                    "id": "fc_call_2",
                    "type": "function_call",
                    "call_id": "call_2",
                    "name": "exec_command",
                    "arguments": '{"cmd":"ls /input"}',
                    "status": "completed",
                }

                # Turn 1 (stream=False): Responses JSON envelope with function_call items
                t1_json_bytes = json.dumps({**t1_req, "stream": False}).encode("utf-8")
                st1_j, _, body1_j = _uds_request(
                    proxy.socket_path,
                    body=t1_json_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(t1_json_bytes)),
                        "Authorization": f"Bearer {dummy}",
                    },
                )
                assert st1_j == 200
                parsed1_j = json.loads(body1_j)
                assert [item["type"] for item in parsed1_j["output"]] == ["message", "function_call", "function_call"]

                # Turn 2: Client sends back assistant message + function_call items + function_call_output items
                t2_req = {
                    "model": "deepseek-chat",
                    "instructions": "Use tools if needed.",
                    "input": [
                        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Analyze snapshot."}]},
                        *completed1["output"],
                        {
                            "type": "function_call_output",
                            "call_id": "call_1",
                            "output": json.dumps(SNAPSHOT_OBJ),
                        },
                        {
                            "type": "function_call_output",
                            "call_id": "call_2",
                            "output": [{"type": "input_text", "text": "request.json\nresult.schema.json"}],
                        },
                    ],
                    "tools": CODEX_0128_MIXED_TOOLS,
                    "stream": True,
                }
                t2_bytes = json.dumps(t2_req).encode("utf-8")
                st2, _, body2 = _uds_request(
                    proxy.socket_path,
                    body=t2_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "Content-Length": str(len(t2_bytes)),
                        "Authorization": f"Bearer {dummy}",
                    },
                )
                assert st2 == 200
                assert json.loads(_extract_sse_completed_text(body2)) == final_result

                # Verify Turn 2 translated Chat Completions messages grouped both tool_calls into one assistant turn
                cap2 = upstream.captured_requests[2].body_json
                assert cap2["messages"] == [
                    {"role": "system", "content": "Use tools if needed."},
                    {"role": "user", "content": "Analyze snapshot."},
                    {
                        "role": "assistant",
                        "content": "Let me inspect the staged snapshot first.",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "read_snapshot",
                                    "arguments": '{"path":"/input/request.json"}',
                                },
                            },
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {
                                    "name": "exec_command",
                                    "arguments": '{"cmd":"ls /input"}',
                                },
                            },
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_1", "content": json.dumps(SNAPSHOT_OBJ)},
                    {"role": "tool", "tool_call_id": "call_2", "content": "request.json\nresult.schema.json"},
                ]
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_deepseek_shim_supports_chunked_request_body_and_passthrough_function_calls_on_openai() -> None:
    openai_tool_sse = (
        "event: response.created\n"
        'data: {"type":"response.created","response":{"id":"r1","status":"in_progress"}}\n\n'
        "event: response.output_item.added\n"
        'data: {"type":"response.output_item.added","item":{"id":"fc1","type":"function_call","call_id":"c1","name":"shell","arguments":"{}"}}\n\n'
        "event: response.completed\n"
        'data: {"type":"response.completed","response":{"id":"r1","status":"completed","output":[{"id":"fc1","type":"function_call","call_id":"c1","name":"shell","arguments":"{}"}]}}\n\n'
    ).encode("utf-8")

    upstream = FakeModelUpstreamServer(
        handler=lambda _req: (200, {"Content-Type": "text/event-stream; charset=utf-8"}, openai_tool_sse)
    )
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"gpt-5.4"}),
                dummy_client_token=dummy,
                max_requests=3,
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
            )
            proxy.start()
            try:
                # Send HTTP/1.1 Transfer-Encoding: chunked directly over UDS
                payload = json.dumps({"model": "gpt-5.4", "input": "hello", "stream": True}).encode("utf-8")
                half = len(payload) // 2
                p1, p2 = payload[:half], payload[half:]
                raw_chunked = (
                    b"POST /v1/responses HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Transfer-Encoding: chunked\r\n"
                    + f"Authorization: Bearer {dummy}\r\n\r\n".encode("ascii")
                    + f"{len(p1):x}\r\n".encode("ascii")
                    + p1
                    + b"\r\n"
                    + f"{len(p2):x}\r\n".encode("ascii")
                    + p2
                    + b"\r\n0\r\n\r\n"
                )
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw_sock:
                    raw_sock.settimeout(3.0)
                    raw_sock.connect(str(proxy.socket_path))
                    raw_sock.sendall(raw_chunked)
                    raw_reply = _recv_until_eof(raw_sock, timeout_sec=3.0).decode("utf-8")
                assert "200 OK" in raw_reply
                assert '"type":"function_call"' in raw_reply
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_proxy_rejects_bad_methods_paths_tokens_oversize_models_and_redirects() -> None:
    upstream = FakeModelUpstreamServer(
        handler=lambda _r: (302, {"Content-Type": "application/json", "Location": "https://evil.example.com"}, b"{}")
    )
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"deepseek-chat"}),
                dummy_client_token=dummy,
                max_requests=5,
                max_request_bytes=1024,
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
            )
            proxy.start()
            try:
                good_body = json.dumps({"model": "deepseek-chat", "input": "hello"}).encode("utf-8")
                good_hdrs = {
                    "Host": "127.0.0.1",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(good_body)),
                    "Authorization": f"Bearer {dummy}",
                }

                # CONNECT forbidden
                st, _, b = _uds_request(proxy.socket_path, method="CONNECT", path="api.deepseek.com:443", headers={"Host": "127.0.0.1"})
                assert st == 405 and json.loads(b)["error"]["code"] == "PROXY_CONNECT_FORBIDDEN"

                # Disallowed path
                st, _, b = _uds_request(proxy.socket_path, path="/v1/chat/completions", body=good_body, headers=good_hdrs)
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_PATH_FORBIDDEN"

                # Wrong client token
                bad_auth = dict(good_hdrs, Authorization=f"Bearer {TEST_UPSTREAM_SECRET}")
                st, _, b = _uds_request(proxy.socket_path, body=good_body, headers=bad_auth)
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_CLIENT_AUTH_INVALID"
                assert TEST_UPSTREAM_SECRET not in b.decode("utf-8")

                # Oversized request body
                huge = json.dumps({"model": "deepseek-chat", "input": "x" * 2000}).encode("utf-8")
                st, _, b = _uds_request(
                    proxy.socket_path,
                    body=huge,
                    headers=dict(good_hdrs, **{"Content-Length": str(len(huge))}),
                )
                assert st == 400 and json.loads(b)["error"]["code"] == "PROXY_REQUEST_SIZE_INVALID"

                # Model not in allowlist
                bad_model = json.dumps({"model": "gpt-4o", "input": "hello"}).encode("utf-8")
                st, _, b = _uds_request(
                    proxy.socket_path,
                    body=bad_model,
                    headers=dict(good_hdrs, **{"Content-Length": str(len(bad_model))}),
                )
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_MODEL_NOT_ALLOWED"

                # Duplicate Content-Length rejected with 400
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
                    raw_reply = _recv_until_eof(raw_sock, timeout_sec=3.0).decode("utf-8")
                assert "400 Bad Request" in raw_reply
                assert "PROXY_DUPLICATE_CONTENT_LENGTH" in raw_reply

                # Nothing reached upstream yet
                assert len(upstream.captured_requests) == 0

                # Valid request hitting upstream 302 redirect is rejected with 502 (never followed)
                st, _, b = _uds_request(proxy.socket_path, body=good_body, headers=good_hdrs)
                assert st == 502
                assert json.loads(b)["error"]["code"] == "PROXY_UPSTREAM_REDIRECT_FORBIDDEN"
                assert TEST_UPSTREAM_SECRET not in b.decode("utf-8")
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


def test_translate_helpers_edge_cases_and_pathological_input_resilience() -> None:
    started = time.monotonic()
    with pytest.raises(ProductionAnalysisError):
        UpstreamEndpointConfig(
            provider_protocol="deepseek_chat_completions",
            host=("a-" * 50000) + "!",
            path="/v1/chat/completions",
            allowed_hosts=frozenset({("a-" * 50000) + "!"}),
        ).validate()

    # Large input + function_call without preceding assistant message
    chat = translate_responses_to_deepseek_chat(
        {
            "model": "deepseek-chat",
            "input": [
                {"type": "message", "role": "user", "content": "hello " + ("a" * 30000)},
                {"type": "function_call", "call_id": "c1", "name": "read_snapshot", "arguments": {"path": "/input/request.json"}},
                {"type": "function_call_output", "call_id": "c1", "output": {"ok": True}},
            ],
            "tools": CODEX_0128_MIXED_TOOLS,
        }
    )
    assert len(chat["tools"]) == 2
    assert chat["messages"][1] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "read_snapshot", "arguments": '{"path":"/input/request.json"}'},
            }
        ],
    }
    assert chat["messages"][2] == {"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'}

    # Empty DeepSeek assistant message (no content and no tool_calls) raises PROXY_BAD_UPSTREAM_RESPONSE
    with pytest.raises(ProductionAnalysisError, match="PROXY_BAD_UPSTREAM_RESPONSE"):
        translate_deepseek_chat_response_bytes(
            json.dumps({"id": "c", "choices": [{"message": {"role": "assistant", "content": ""}}]}).encode("utf-8")
        )

    assert (time.monotonic() - started) < 1.0


# ---------------------------------------------------------------------------
# 5. Mode B Single-Task Production Adapter (Default-Closed & Lifecycle)
# ---------------------------------------------------------------------------


def test_production_adapter_is_default_on_and_explicit_disable_fails_closed(tmp_path: Path) -> None:
    called = {"executor": 0, "cred": 0}
    upstream = UpstreamEndpointConfig(
        provider_protocol="deepseek_chat_completions",
        host="api.deepseek.com",
        path="/v1/chat/completions",
    )
    default_cfg = ProductionAdapterConfig(
        unit_config=_sample_unit_config(),
        upstream=upstream,
        allowed_models=frozenset({"deepseek-chat"}),
        jobs_dir=tmp_path / "jobs",
        proxy_socket_dir=tmp_path / "proxy",
    )
    assert default_cfg.enabled is True

    cfg = ProductionAdapterConfig(
        unit_config=_sample_unit_config(),
        upstream=upstream,
        allowed_models=frozenset({"deepseek-chat"}),
        jobs_dir=tmp_path / "jobs",
        proxy_socket_dir=tmp_path / "proxy",
        enabled=False,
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


def test_production_adapter_mode_b_end_to_end_multiturn_deepseek_shim_and_cleanup() -> None:
    result_obj = _valid_result_v1()
    result_json_text = json.dumps(result_obj, ensure_ascii=False, separators=(",", ":"))
    turn1_reply = json.dumps(
        {
            "id": "chatcmpl_adapter_t1",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_read_1",
                                "type": "function",
                                "function": {"name": "read_snapshot", "arguments": '{"path":"/input/request.json"}'},
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
        }
    ).encode("utf-8")
    turn2_reply = json.dumps(
        {
            "id": "chatcmpl_adapter_t2",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": result_json_text},
                }
            ],
            "usage": {"prompt_tokens": 90, "completion_tokens": 45, "total_tokens": 135},
        }
    ).encode("utf-8")
    turn_idx = {"i": 0}

    def _handler(_req: Any) -> tuple[int, dict[str, str], bytes]:
        i = turn_idx["i"]
        turn_idx["i"] += 1
        return (200, {"Content-Type": "application/json"}, turn1_reply if i == 0 else turn2_reply)

    upstream = FakeModelUpstreamServer(handler=_handler)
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
                cleanup_on_finish=True,
            )

            def _offline_mode_b_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
                staged_input = ctx.input_file.read_bytes()
                assert TEST_UPSTREAM_SECRET.encode() not in staged_input
                assert ctx.schema_file.is_file()
                assert ctx.dummy_client_token.startswith("dummy-")
                assert ctx.dummy_client_token != TEST_UPSTREAM_SECRET
                validate_production_codex_argv(ctx.codex_argv)
                validate_production_mode_b_service_unit(ctx.service_unit_text, expected_loopback_port=18443)

                bridge = LoopbackToUdsBridge(socket_path=ctx.socket_path, port=0)
                b_host, b_port = bridge.start()
                try:
                    def _post_responses(payload_obj: dict[str, Any]) -> bytes:
                        body = json.dumps(payload_obj).encode("utf-8")
                        conn = http.client.HTTPConnection(b_host, b_port, timeout=5.0)
                        try:
                            conn.request(
                                "POST",
                                "/v1/responses",
                                body=body,
                                headers={
                                    "Host": f"{b_host}:{b_port}",
                                    "Content-Type": "application/json",
                                    "Content-Length": str(len(body)),
                                    "Authorization": f"Bearer {ctx.dummy_client_token}",
                                    "originator": "codex_cli_rs",
                                },
                            )
                            resp = conn.getresponse()
                            raw = resp.read()
                            assert resp.status == 200
                            return raw
                        finally:
                            conn.close()

                    # Turn 1: model requests tool call
                    sse1 = _post_responses(
                        {
                            "model": "deepseek-chat",
                            "instructions": "Analyze snapshot and return JSON.",
                            "input": "Inspect /input/request.json",
                            "stream": True,
                            "tools": CODEX_0128_MIXED_TOOLS,
                            "tool_choice": "auto",
                        }
                    )
                    resp1 = _extract_sse_completed_response(sse1)
                    assert resp1["output"][0]["type"] == "function_call"

                    # Turn 2: return function_call_output and get final JSON
                    sse2 = _post_responses(
                        {
                            "model": "deepseek-chat",
                            "instructions": "Analyze snapshot and return JSON.",
                            "input": [
                                {"type": "message", "role": "user", "content": "Inspect /input/request.json"},
                                *resp1["output"],
                                {
                                    "type": "function_call_output",
                                    "call_id": resp1["output"][0]["call_id"],
                                    "output": staged_input.decode("utf-8"),
                                },
                            ],
                            "stream": True,
                            "tools": CODEX_0128_MIXED_TOOLS,
                        }
                    )
                finally:
                    bridge.stop()

                out_text = _extract_sse_completed_text(sse2)
                (ctx.out_dir / "home").mkdir(exist_ok=True)
                (ctx.out_dir / "tmp").mkdir(exist_ok=True)
                ctx.result_file.write_text(out_text, encoding="utf-8")
                return SandboxExecutionResult(exit_code=0, timed_out=False)

            adapter = ProductionModeBAdapter(
                cfg,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                executor=_offline_mode_b_executor,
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
            assert len(outcome.audit.proxy_audit_events) == 2
            assert outcome.audit.result_sha256 == hashlib.sha256(result_json_text.encode("utf-8")).hexdigest()
            assert TEST_UPSTREAM_SECRET not in json.dumps(outcome.audit.to_dict())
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
            assert occupied_dir.exists()
    finally:
        upstream.stop()


def test_systemctl_argv_builders_reject_invalid_unit_names() -> None:
    assert build_systemctl_start_argv(UNIT_NAME) == ("systemctl", "start", "--wait", UNIT_NAME)
    assert build_systemctl_cleanup_argvs(UNIT_NAME) == (
        ("systemctl", "stop", UNIT_NAME),
        ("systemctl", "reset-failed", UNIT_NAME),
    )
    custom_unit = f"om-analysis-canary@{RUN_ID}.service"
    assert build_systemctl_start_argv(custom_unit, unit_template="om-analysis-canary@%i.service") == (
        "systemctl",
        "start",
        "--wait",
        custom_unit,
    )
    with pytest.raises(ProductionAnalysisError, match="INVALID_UNIT_NAME"):
        build_systemctl_start_argv(UNIT_NAME, unit_template="om-analysis-canary@%i.service")
    with pytest.raises(ProductionAnalysisError, match="INVALID_UNIT_NAME"):
        build_systemctl_start_argv("sshd.service")
    with pytest.raises(ProductionAnalysisError, match="INVALID_UNIT_NAME"):
        build_systemctl_start_argv(f"sshd@{RUN_ID}.service")
    with pytest.raises(ProductionAnalysisError, match="INVALID_TRIAL_RUN_ID"):
        build_systemctl_start_argv("om-analysis-modeb@../evil.service")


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
        wall_timeout_sec=181.0,
    )
    with pytest.raises(ProductionAnalysisError, match="INVALID_WALL_TIMEOUT"):
        cfg.validate()
    replace(cfg, wall_timeout_sec=180.0).validate()


def test_production_adapter_default_job_proxy_dir_permissions_and_custom_template() -> None:
    result_obj = _valid_result_v1()
    result_json_text = json.dumps(result_obj, ensure_ascii=False, separators=(",", ":"))
    deepseek_reply = json.dumps(
        {
            "id": "chatcmpl_ecs_modeb",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": result_json_text},
                }
            ],
            "usage": {"prompt_tokens": 40, "completion_tokens": 30, "total_tokens": 70},
        }
    ).encode("utf-8")

    upstream = FakeModelUpstreamServer(
        handler=lambda _req: (200, {"Content-Type": "application/json"}, deepseek_reply)
    )
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            tmp_root = Path(tmp)
            custom_unit_name = f"om-analysis-ecs@{RUN_ID}.service"

            cfg = ProductionAdapterConfig(
                enabled=True,
                unit_config=ProductionModeBUnitConfig(
                    limits=_sample_limits(),
                    unit_template="om-analysis-ecs@%i.service",
                ),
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
                cleanup_on_finish=True,
            )

            observed_modes: dict[str, int] = {}

            def _ecs_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
                assert ctx.unit_name == custom_unit_name
                assert ctx.socket_path == tmp_root / "jobs" / RUN_ID / "proxy" / "model.sock"
                observed_modes["proxy_dir"] = stat.S_IMODE(ctx.socket_path.parent.stat().st_mode)
                observed_modes["socket_file"] = stat.S_IMODE(ctx.socket_path.stat().st_mode)

                req_body = json.dumps(
                    {
                        "model": "deepseek-chat",
                        "instructions": "Codex coding prompt mentioning https://. docs",
                        "input": ctx.input_file.read_text(encoding="utf-8"),
                        "stream": True,
                        "store": False,
                        "tools": CODEX_0128_MIXED_TOOLS,
                        "client_metadata": {"turn": 1},
                        "include": ["reasoning.encrypted_content"],
                        "prompt_cache_key": "k-1",
                    }
                ).encode("utf-8")
                st, _, raw_sse = _uds_request(
                    ctx.socket_path,
                    body=req_body,
                    headers={
                        "Host": "127.0.0.1:18443",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(req_body)),
                        "Authorization": f"Bearer {ctx.dummy_client_token}",
                        "originator": "codex_cli_rs",
                        "x-custom-codex-trace": "trace-123",
                    },
                )
                assert st == 200
                ctx.result_file.write_text(_extract_sse_completed_text(raw_sse), encoding="utf-8")
                return SandboxExecutionResult(exit_code=0)

            adapter = ProductionModeBAdapter(
                cfg,
                credential_provider=lambda: TEST_UPSTREAM_SECRET,
                executor=_ecs_executor,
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
            assert outcome.audit.cleanup_ok is True
            expected_dir_bit = stat.S_ISGID if sys.platform == "linux" else 0
            assert observed_modes == {"proxy_dir": 0o550 | expected_dir_bit, "socket_file": 0o660}
            assert "x-custom-codex-trace" not in upstream.captured_requests[0].headers
            assert "originator" not in upstream.captured_requests[0].headers
            assert not (tmp_root / "jobs" / RUN_ID).exists()
    finally:
        upstream.stop()


# ---------------------------------------------------------------------------
# 6. Regression Tests for Locked Findings #02, #03, #04, #12, #13, #14, #15, #16
# ---------------------------------------------------------------------------


def test_finding_04_json_schema_injected_and_json_keyword_guaranteed() -> None:
    # 1. json_schema injects compact schema + JSON instruction even without instructions
    schema = {"type": "object", "properties": {"score": {"type": "integer"}}, "required": ["score"]}
    chat = translate_responses_to_deepseek_chat(
        {
            "model": "deepseek-chat",
            "input": "Evaluate position risk.",
            "text": {"format": {"type": "json_schema", "name": "risk_score", "schema": schema}},
        }
    )
    assert chat["response_format"] == {"type": "json_object"}
    assert chat["messages"][0]["role"] == "system"
    assert "risk_score" in chat["messages"][0]["content"]
    assert '"required":["score"]' in chat["messages"][0]["content"]
    assert "json" in chat["messages"][0]["content"].lower()

    # 2. json_object without any 'json' word in prompt still guarantees 'json' appears in messages
    chat2 = translate_responses_to_deepseek_chat(
        {
            "model": "deepseek-chat",
            "input": "Summarize AAPL put strike pressure.",
            "text": {"format": {"type": "json_object"}},
        }
    )
    assert chat2["response_format"] == {"type": "json_object"}
    assert any("json" in str(m.get("content") or "").lower() for m in chat2["messages"])


def test_finding_14_finish_reason_sse_sequence_number_and_large_sse_response() -> None:
    # 1. finish_reason="length" -> status="incomplete", response.incomplete, monotonic sequence_number
    # 2. finish_reason="content_filter" -> reason="content_filter"
    # 3. 250KB response under max_response_bytes=524288 succeeds as SSE (no 5x bloat false 502)
    big_text = "A" * 250_000
    replies = [
        (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "id": "chatcmpl_len",
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {"role": "assistant", "content": "truncated output"},
                        }
                    ],
                }
            ).encode("utf-8"),
        ),
        (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "id": "chatcmpl_cf",
                    "choices": [
                        {
                            "finish_reason": "content_filter",
                            "message": {"role": "assistant", "content": "filtered"},
                        }
                    ],
                }
            ).encode("utf-8"),
        ),
        (
            200,
            {"Content-Type": "application/json"},
            json.dumps(
                {
                    "id": "chatcmpl_big",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": big_text},
                        }
                    ],
                }
            ).encode("utf-8"),
        ),
    ]
    idx = {"i": 0}

    def _handler(_req: Any) -> tuple[int, dict[str, str], bytes]:
        i = idx["i"]
        idx["i"] += 1
        return replies[i]

    upstream = FakeModelUpstreamServer(handler=_handler)
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"deepseek-chat"}),
                dummy_client_token=dummy,
                max_requests=5,
                max_response_bytes=524_288,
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
            )
            proxy.start()
            try:
                # 1. length (SSE)
                req1 = json.dumps({"model": "deepseek-chat", "input": "hi", "stream": True}).encode("utf-8")
                st1, _, body1 = _uds_request(
                    proxy.socket_path,
                    body=req1,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(req1)), "Authorization": f"Bearer {dummy}"},
                )
                assert st1 == 200
                evs1 = _parse_sse_events(body1)
                seqs1 = [obj["sequence_number"] for _, obj in evs1]
                assert seqs1 == list(range(len(evs1)))
                assert evs1[-1][0] == "response.incomplete"
                assert evs1[-1][1]["response"]["status"] == "incomplete"
                assert evs1[-1][1]["response"]["incomplete_details"] == {"reason": "max_output_tokens"}

                # 2. content_filter (JSON)
                req2 = json.dumps({"model": "deepseek-chat", "input": "hi", "stream": False}).encode("utf-8")
                st2, _, body2 = _uds_request(
                    proxy.socket_path,
                    body=req2,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(req2)), "Authorization": f"Bearer {dummy}"},
                )
                assert st2 == 200
                parsed2 = json.loads(body2)
                assert parsed2["status"] == "incomplete"
                assert parsed2["incomplete_details"] == {"reason": "content_filter"}

                # 3. 250KB SSE succeeds without 5x bloat 502
                st3, _, body3 = _uds_request(
                    proxy.socket_path,
                    body=req1,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(req1)), "Authorization": f"Bearer {dummy}"},
                )
                assert st3 == 200
                assert len(body3) > 524_288
                assert _extract_sse_completed_text(body3) == big_text
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_finding_15_multiturn_invariants_reasoning_fallback_and_upstream_error_status_codes() -> None:
    # 1. Intervening assistant text merged with assistant(tool_calls); orphan tool output dropped;
    #    mid-conversation developer hoisted to front system.
    chat = translate_responses_to_deepseek_chat(
        {
            "model": "deepseek-chat",
            "instructions": "Base instructions.",
            "input": [
                {"type": "message", "role": "user", "content": "Check risk."},
                {"type": "function_call", "call_id": "c_valid", "name": "read_snapshot", "arguments": "{}"},
                {"type": "function_call", "call_id": "c_bad", "name": "", "arguments": "{}"},
                {"type": "message", "role": "assistant", "content": "Reading snapshot now."},
                {"type": "function_call_output", "call_id": "c_valid", "output": '{"ok":true}'},
                {"type": "function_call_output", "call_id": "c_bad", "output": "should be dropped"},
                {"type": "function_call_output", "call_id": "c_orphan", "output": "also dropped"},
                {"type": "message", "role": "developer", "content": "Late developer directive."},
                {"type": "message", "role": "user", "content": "Proceed."},
            ],
        }
    )
    assert chat["messages"] == [
        {"role": "system", "content": "Base instructions."},
        {"role": "system", "content": "Late developer directive."},
        {"role": "user", "content": "Check risk."},
        {
            "role": "assistant",
            "content": "Reading snapshot now.",
            "tool_calls": [
                {"id": "c_valid", "type": "function", "function": {"name": "read_snapshot", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c_valid", "content": '{"ok":true}'},
        {"role": "user", "content": "Proceed."},
    ]

    # 2. deepseek-reasoner reasoning_content fallback when content & tool_calls are empty
    items, digest, _, _, inc = translate_deepseek_chat_response_bytes(
        json.dumps(
            {
                "id": "chatcmpl_r1",
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"role": "assistant", "content": None, "reasoning_content": "Step-by-step thought"},
                    }
                ],
            }
        ).encode("utf-8")
    )
    assert items[0]["type"] == "message"
    assert items[0]["content"][0]["text"] == "Step-by-step thought"
    assert digest == hashlib.sha256(b"Step-by-step thought").hexdigest()
    assert inc == {"reason": "max_output_tokens"}

    # 3. Upstream 400 / 402 / 429 preserve HTTP status code & redacted error summary
    upstream_errors = [
        (400, {"Content-Type": "application/json"}, json.dumps({"error": {"type": "invalid_request_error", "message": f"bad params with {TEST_UPSTREAM_SECRET}"}}).encode("utf-8")),
        (402, {"Content-Type": "application/json"}, json.dumps({"error": {"code": "insufficient_balance", "message": "Insufficient balance"}}).encode("utf-8")),
        (429, {"Content-Type": "application/json"}, json.dumps({"error": {"type": "rate_limit_error", "message": "Too many requests"}}).encode("utf-8")),
    ]
    eidx = {"i": 0}

    def _err_handler(_req: Any) -> tuple[int, dict[str, str], bytes]:
        i = eidx["i"]
        eidx["i"] += 1
        return upstream_errors[i]

    upstream = FakeModelUpstreamServer(handler=_err_handler)
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            dummy = generate_one_time_dummy_token()
            auth = ProductionProxyRunAuth(
                run_id=RUN_ID,
                allowed_models=frozenset({"deepseek-chat"}),
                dummy_client_token=dummy,
                max_requests=5,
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
            )
            proxy.start()
            try:
                req = json.dumps({"model": "deepseek-chat", "input": "hi"}).encode("utf-8")
                hdrs = {"Content-Type": "application/json", "Content-Length": str(len(req)), "Authorization": f"Bearer {dummy}"}
                for expected_status, expected_snippet in (
                    (400, "invalid_request_error"),
                    (402, "insufficient_balance"),
                    (429, "rate_limit_error"),
                ):
                    st, _, body = _uds_request(proxy.socket_path, body=req, headers=hdrs)
                    assert st == expected_status
                    text = body.decode("utf-8")
                    assert TEST_UPSTREAM_SECRET not in text
                    err_obj = json.loads(text)["error"]
                    assert err_obj["code"] == f"PROXY_UPSTREAM_HTTP_{expected_status}"
                    assert expected_snippet in err_obj["message"]
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_finding_16_loopback_bridge_forwards_chunked_requests_end_to_end() -> None:
    deepseek_reply = json.dumps(
        {
            "id": "chatcmpl_chunked",
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"ok":true}'}}],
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
                max_requests=3,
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
            )
            proxy.start()
            bridge = LoopbackToUdsBridge(socket_path=proxy.socket_path, port=0)
            b_host, b_port = bridge.start()
            try:
                payload = json.dumps({"model": "deepseek-chat", "input": "chunked through bridge", "stream": False}).encode("utf-8")
                p1, p2 = payload[:18], payload[18:]
                raw_chunked = (
                    b"POST /v1/responses HTTP/1.1\r\n"
                    + f"Host: {b_host}:{b_port}\r\n".encode("ascii")
                    + b"Content-Type: application/json\r\n"
                    + b"Transfer-Encoding: chunked\r\n"
                    + f"Authorization: Bearer {dummy}\r\n\r\n".encode("ascii")
                    + f"{len(p1):x}\r\n".encode("ascii") + p1 + b"\r\n"
                    + f"{len(p2):x}\r\n".encode("ascii") + p2 + b"\r\n0\r\n\r\n"
                )
                with socket.create_connection((b_host, b_port), timeout=5.0) as sock:
                    sock.sendall(raw_chunked)
                    reply = _recv_until_eof(sock, timeout_sec=5.0).decode("utf-8")
                assert "200 OK" in reply
                reply_json = json.loads(reply.split("\r\n\r\n", 1)[1])
                assert reply_json["output"][0]["content"][0]["text"] == '{"ok":true}'
                assert bridge.forwarded_requests == 1
                assert bridge.successful_requests == 1

                # Truncated Content-Length request rejected with 400 ADAPTER_TRUNCATED_REQUEST
                raw_trunc = (
                    b"POST /v1/responses HTTP/1.1\r\n"
                    + f"Host: {b_host}:{b_port}\r\n".encode("ascii")
                    + b"Content-Type: application/json\r\n"
                    + b"Content-Length: 100\r\n\r\nshort"
                )
                with socket.create_connection((b_host, b_port), timeout=5.0) as sock:
                    sock.sendall(raw_trunc)
                    sock.shutdown(socket.SHUT_WR)
                    trunc_reply = _recv_until_eof(sock, timeout_sec=5.0).decode("utf-8")
                assert "400 Bad Request" in trunc_reply
                assert "ADAPTER_TRUNCATED_REQUEST" in trunc_reply
            finally:
                bridge.stop()
                proxy.stop()
    finally:
        upstream.stop()


def test_findings_02_03_12_13_runtime_handoff_permissions_proxy_path_egress_and_sigint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os as _os

    # #12 config validation rejects proxy_socket_host_root without proxy_socket_dir
    with pytest.raises(ProductionAnalysisError, match="INVALID_PROXY_SOCKET_CONFIG"):
        ProductionAdapterConfig(
            enabled=True,
            unit_config=ProductionModeBUnitConfig(
                limits=_sample_limits(),
                proxy_socket_host_root="/run/om-analysis-proxy",
            ),
            upstream=UpstreamEndpointConfig(
                provider_protocol="deepseek_chat_completions",
                host="api.deepseek.com",
                path="/v1/chat/completions",
            ),
            allowed_models=frozenset({"deepseek-chat"}),
            jobs_dir=Path("/tmp/om-unused-jobs"),
            proxy_socket_dir=None,
        ).validate()

    result_obj = _valid_result_v1()
    result_text = json.dumps(result_obj, ensure_ascii=False, separators=(",", ":"))
    leaked_obj = _valid_result_v1(summary="Account lx_real_secret has put pressure.")
    leaked_text = json.dumps(leaked_obj, ensure_ascii=False, separators=(",", ":"))

    replies = [
        (200, {"Content-Type": "application/json"}, json.dumps({"id": "c1", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": result_text}}]}).encode("utf-8")),
        (200, {"Content-Type": "application/json"}, json.dumps({"id": "c2", "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": leaked_text}}]}).encode("utf-8")),
    ]
    ridx = {"i": 0}
    upstream = FakeModelUpstreamServer(handler=lambda _r: replies[ridx.__setitem__("i", ridx["i"] + 1) or (ridx["i"] - 1)])
    host, port = upstream.start()
    try:
        with _short_uds_dir() as tmp:
            tmp_root = Path(tmp)
            cfg = ProductionAdapterConfig(
                enabled=True,
                unit_config=ProductionModeBUnitConfig(
                    limits=_sample_limits(),
                    proxy_socket_host_root="/run/om-analysis-proxy",
                ),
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
                cleanup_on_finish=True,
            )

            # Verify #02 runtime.json handoff, #03 permissions under strict umask 0o077, and #12 /proxy subdir alignment
            observed: dict[str, Any] = {}
            old_umask = _os.umask(0o077)
            try:
                def _inspect_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
                    # #02: runtime.json carries dummy_client_token & model_id without real secret
                    rt = json.loads(ctx.runtime_file.read_text(encoding="utf-8"))
                    assert rt["dummy_client_token"] == ctx.dummy_client_token
                    assert rt["model_id"] == "deepseek-chat"
                    assert rt["run_id"] == RUN_ID
                    assert TEST_UPSTREAM_SECRET not in ctx.runtime_file.read_text(encoding="utf-8")
                    assert ctx.dummy_client_token not in ctx.input_file.read_text(encoding="utf-8")
                    observed["runtime_mode"] = stat.S_IMODE(ctx.runtime_file.stat().st_mode)

                    # #03: directory permissions survive umask 0o077
                    observed["job_dir"] = stat.S_IMODE(ctx.out_dir.parent.stat().st_mode)
                    observed["input_dir"] = stat.S_IMODE(ctx.input_file.parent.stat().st_mode)
                    observed["out_dir"] = stat.S_IMODE(ctx.out_dir.stat().st_mode)
                    observed["out_home"] = stat.S_IMODE((ctx.out_dir / "home").stat().st_mode)
                    observed["out_tmp"] = stat.S_IMODE((ctx.out_dir / "tmp").stat().st_mode)

                    # #12: separate proxy_socket_dir uses <proxy_root>/<run_id>/proxy/model.sock matching BindPaths
                    assert ctx.socket_path == tmp_root / "proxy" / RUN_ID / "proxy" / "model.sock"
                    svc = validate_production_mode_b_service_unit(
                        ctx.service_unit_text,
                        expected_loopback_port=18443,
                        expected_proxy_socket_host_root="/run/om-analysis-proxy",
                    )
                    bind_src = svc["BindPaths"][1].split(":")[0].replace("%i", RUN_ID)
                    assert bind_src.endswith(f"/{RUN_ID}/proxy")
                    assert ctx.socket_path.parent.name == "proxy"

                    req_body = json.dumps({"model": rt["model_id"], "input": "go", "stream": False}).encode("utf-8")
                    st, _, resp_body = _uds_request(
                        ctx.socket_path,
                        body=req_body,
                        headers={
                            "Content-Type": "application/json",
                            "Content-Length": str(len(req_body)),
                            "Authorization": f"Bearer {rt['dummy_client_token']}",
                        },
                    )
                    assert st == 200
                    ctx.result_file.write_text(json.loads(resp_body)["output"][0]["content"][0]["text"], encoding="utf-8")
                    return SandboxExecutionResult(exit_code=0)

                adapter = ProductionModeBAdapter(
                    cfg,
                    credential_provider=lambda: TEST_UPSTREAM_SECRET,
                    executor=_inspect_executor,
                )
                req = ProductionTaskRequest(
                    run_id=RUN_ID,
                    kind="weekly",
                    scope=SCOPE_US_A,
                    snapshot_sha256=SNAPSHOT_SHA,
                    input_payload=SNAPSHOT_OBJ,
                    model_id="deepseek-chat",
                    real_account_labels=("lx_real_secret",),
                )
                out1 = adapter.run_single_task(req)
                assert out1.ok is True
                expected_dir_bit = stat.S_ISGID if sys.platform == "linux" else 0
                assert observed == {
                    "runtime_mode": 0o440,
                    "job_dir": 0o750 | expected_dir_bit,
                    "input_dir": 0o750 | expected_dir_bit,
                    "out_dir": 0o770 | expected_dir_bit,
                    "out_home": 0o770 | expected_dir_bit,
                    "out_tmp": 0o770 | expected_dir_bit,
                }
                assert not (tmp_root / "proxy" / RUN_ID).exists()

                # #13a: AnalysisExportError from real-account literal leak on /out/result.json is caught fail-closed
                cleanup_calls: list[str] = []
                adapter_egress = ProductionModeBAdapter(
                    cfg,
                    credential_provider=lambda: TEST_UPSTREAM_SECRET,
                    executor=_inspect_executor,
                    cleanup_executor=lambda ctx: cleanup_calls.append(ctx.unit_name),
                )
                out2 = adapter_egress.run_single_task(req)
                assert out2.ok is False
                assert out2.reason_code == "EGRESS_FORBIDDEN_LITERAL"
                assert out2.audit.cleanup_ok is True
                assert cleanup_calls == [UNIT_NAME]
                assert not (tmp_root / "jobs" / RUN_ID).exists()
                assert not (tmp_root / "proxy" / RUN_ID).exists()

                # #13b: KeyboardInterrupt during executor still runs cleanup_executor before rmtree
                cleanup_calls.clear()

                def _interrupt_executor(_ctx: SandboxExecutionContext) -> SandboxExecutionResult:
                    raise KeyboardInterrupt("simulated SIGINT")

                adapter_sigint = ProductionModeBAdapter(
                    cfg,
                    credential_provider=lambda: TEST_UPSTREAM_SECRET,
                    executor=_interrupt_executor,
                    cleanup_executor=lambda ctx: cleanup_calls.append(ctx.unit_name),
                )
                with pytest.raises(KeyboardInterrupt):
                    adapter_sigint.run_single_task(req)
                assert cleanup_calls == [UNIT_NAME]
                assert not (tmp_root / "jobs" / RUN_ID).exists()
                assert not (tmp_root / "proxy" / RUN_ID).exists()
            finally:
                _os.umask(old_umask)
    finally:
        upstream.stop()
