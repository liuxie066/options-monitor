"""Stage 1b-0 offline tests: pinned artifact spec, mutually exclusive systemd templates,
fake auth-injecting UDS proxy (T11 protocol & T08 egress), Mode B loopback->UDS adapter,
three canonical result fixtures (normal / gaps / empty findings), and fail-closed 1b-0 gate.

Honesty boundary:
- All tests here run 100% offline with synthetic data, fake tokens, local UDS, and an offline
  Python stub subprocess where an adapter child is needed.
- On macOS hosts (non-Linux), these tests verify the 1b-0 protocol harness, template rendering/
  validation, proxy enforcement, adapter bridge, and fail-closed gate logic. They NEVER claim
  real Linux systemd / PrivateNetwork / RootDirectory / pinned Linux Codex CLI execution (T09–T10
  and live Linux kernel SO_PEERCRED/cgroup verification remain explicitly blocked until run on
  an approved isolated Linux host with an approved pinned Linux Codex artifact).
"""

from __future__ import annotations

from dataclasses import replace
import errno
import hashlib
import re
import http.client
import json
import os
from pathlib import Path
import platform
import socket
import sys
import tempfile
import textwrap
import time
from typing import Any

import pytest

from src.application.analysis.contracts import SNAPSHOT_SCHEMA_VERSION, canonical_json_sha256
from src.application.analysis.trial_1b0 import evidence_gate, fake_proxy
from src.application.analysis.trial_1b0 import (
    ANALYSIS_RESULT_SCHEMA_VERSION,
    ANALYSIS_RESULT_V1_SCHEMA,
    DUMMY_API_KEY_PLACEHOLDER,
    FAKE_UPSTREAM_TOKEN_DEFAULT,
    FakeModelUpstreamServer,
    PeerIdentity,
    PinnedCliArtifact,
    REQUIRED_EVIDENCE_ITEMS,
    SandboxResourceLimits,
    SliceResourceLimits,
    Trial1b0Error,
    Trial1b0EvidenceItem,
    TrialAuthProxyServer,
    TrialProxyRunAuth,
    audit_host_for_1b0,
    build_codex_exec_argv,
    build_fake_responses_json,
    build_fake_responses_sse,
    evaluate_1b0_gate,
    parse_and_validate_result_v1_bytes,
    render_om_analysis_service_unit,
    render_om_analysis_slice_unit,
    run_linux_sandbox_self_probe,
    run_mode_b_adapter_trial,
    validate_codex_exec_argv,
    validate_rendered_service_unit,
    validate_rendered_slice_unit,
    validate_result_v1_payload,
    validate_trial_run_id,
)


RUN_ID = "0123456789abcdef0123456789abcdef"
CGROUP = f"0::/omanalysis.slice/om-analysis@{RUN_ID}.service"
FACTS = {
    "normal": {"f_aapl_put_reject": (4, "count"), "f_aapl_put_min": (180, "USD"), "f_aapl_dist_pct": (5.25, "%")},
    "with_gaps": {"f_observed_cnt": (2, "count")},
    "empty_findings": {},
}
BIN_SHA = "b" * 64
ROOTFS_SHA = "c" * 64
PINNED_MODEL = "gpt-5.4-offline-fixture"
SCOPE_US_A = {
    "account_alias": "account_a",
    "market": "US",
    "as_of": "2026-12-14T00:00:00Z",
    "schema_version": SNAPSHOT_SCHEMA_VERSION,
}


def _short_uds_dir() -> tempfile.TemporaryDirectory[str]:
    """Use /tmp directly so AF_UNIX socket paths stay well below macOS 104-byte sun_path limit."""
    return tempfile.TemporaryDirectory(prefix="om1b0-", dir="/tmp")


def _sample_limits() -> tuple[SliceResourceLimits, SandboxResourceLimits]:
    sl = SliceResourceLimits(memory_high="1536M", memory_max="2G", cpu_quota="150%", tasks_max=128)
    wk = SandboxResourceLimits(
        file_max="16M",
        memory_high="768M",
        memory_max="1G",
        cpu_quota="100%",
        tasks_max=64,
    )
    return sl, wk


def _sample_artifact(*, mode: str = "mode_b_loopback_uds", loopback_port: int | None = 18443) -> PinnedCliArtifact:
    return PinnedCliArtifact(
        cli_name="codex",
        cli_version="0.177.3",
        linux_arch="x86_64",
        binary_sha256=BIN_SHA,
        rootfs_image_sha256=ROOTFS_SHA,
        transport_mode=mode,  # type: ignore[arg-type]
        wire_api="responses",
        model_id=PINNED_MODEL,
        max_requests=1,
        max_request_bytes=131072,
        max_response_bytes=262144,
        max_sse_frames=256,
        provenance_source="synthetic-offline-fixture",
        approved_by_ref="synthetic-no-approval",
        loopback_port=loopback_port,
    )


def _snapshot(case: str) -> dict[str, Any]:
    return {"case": case, "scope": SCOPE_US_A, "facts": FACTS[case]}


def _assert_fixture_evidence(case: str, result: dict[str, Any]) -> None:
    """Check only the fixed English fixture vocabulary, per statement."""
    assert result["snapshot_sha256"] == canonical_json_sha256(_snapshot(case))
    for row in [result, *result["findings"], *result["risks"], *result["limitations"]]:
        refs = row["evidence_refs"]
        for ref in refs:
            assert FACTS[case][ref["fact_id"]] == (ref["value"], ref["unit"])
        text = " ".join(row.get(key, "") for key in ("summary", "topic", "interpretation", "text"))
        for match in re.finditer(r"\d+(?:\.\d+)?", text):
            unit = "count" if text[match.end():].startswith((" strike rejections", " observed rejections")) else None
            assert unit and sum((ref["value"], ref["unit"]) == (float(match[0]), unit) for ref in refs) == 1


def _fixture_result(kind_case: str) -> dict[str, Any]:
    if kind_case == "normal":
        return {
            "schema_version": ANALYSIS_RESULT_SCHEMA_VERSION,
            "run_id": RUN_ID,
            "kind": "weekly",
            "scope": dict(SCOPE_US_A),
            "snapshot_sha256": canonical_json_sha256(_snapshot(kind_case)),
            "summary": "Account A US weekly snapshot shows put boundary pressure on AAPL with complete coverage.",
            "evidence_refs": [{"fact_id": "f_aapl_put_reject", "value": 4, "unit": "count"}],
            "findings": [
                {
                    "topic": "AAPL sell_put min_strike pressure",
                    "interpretation": "Observed 4 strike rejections against the configured AAPL put boundary.",
                    "evidence_refs": [
                        {"fact_id": "f_aapl_put_min", "value": 180.0, "unit": "USD"},
                        {"fact_id": "f_aapl_put_reject", "value": 4, "unit": "count"},
                    ],
                }
            ],
            "risks": [
                {
                    "text": "Short-term volatility could move spot closer to the lower strike bound.",
                    "evidence_refs": [{"fact_id": "f_aapl_dist_pct", "value": 5.25, "unit": "%"}],
                }
            ],
            "limitations": [
                {
                    "text": "Draft review only; configuration parameters are unchanged.",
                    "evidence_refs": [],
                }
            ],
        }
    if kind_case == "with_gaps":
        return {
            "schema_version": ANALYSIS_RESULT_SCHEMA_VERSION,
            "run_id": RUN_ID,
            "kind": "weekly",
            "scope": dict(SCOPE_US_A),
            "snapshot_sha256": canonical_json_sha256(_snapshot(kind_case)),
            "summary": "Coverage is partial due to stale price and partial universe gaps.",
            "evidence_refs": [{"fact_id": "f_observed_cnt", "value": 2, "unit": "count"}],
            "findings": [
                {
                    "topic": "Observed subset rejections",
                    "interpretation": "Only 2 observed rejections were recorded; full weekly totals are unavailable.",
                    "evidence_refs": [{"fact_id": "f_observed_cnt", "value": 2, "unit": "count"}],
                }
            ],
            "risks": [],
            "limitations": [
                {
                    "text": "Snapshot has partial coverage and stale price gaps; full totals are null.",
                    "evidence_refs": [],
                }
            ],
        }
    if kind_case == "empty_findings":
        return {
            "schema_version": ANALYSIS_RESULT_SCHEMA_VERSION,
            "run_id": RUN_ID,
            "kind": "weekly",
            "scope": dict(SCOPE_US_A),
            "snapshot_sha256": canonical_json_sha256(_snapshot(kind_case)),
            "summary": "No boundary pressure anomalies observed in this weekly snapshot.",
            "evidence_refs": [],
            "findings": [],
            "risks": [],
            "limitations": [
                {
                    "text": "Available observations provide no basis for a boundary finding.",
                    "evidence_refs": [],
                }
            ],
        }
    raise ValueError(f"Unknown fixture case: {kind_case}")


def _uds_http_request(
    socket_path: Path,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5.0)
    sock.connect(str(socket_path))
    try:
        # Early rejections may close immediately after headers. Send the small fixture
        # in one write and still require a complete HTTP response with the expected code.
        req_headers = {"Host": "localhost", "Connection": "close", **(headers or {})}
        req_headers.setdefault("Content-Length", str(len(body)))
        head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in req_headers.items())
        sock.sendall((head + "\r\n").encode("ascii") + body)
        resp = http.client.HTTPResponse(sock)
        resp.begin()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        resp_body = resp.read()
        return int(resp.status), resp_headers, resp_body
    finally:
        sock.close()


# ---------------------------------------------------------------------------
# 1. Pinned Artifact, run_id, Fixed Argv & Systemd Template Mutual Exclusion
# ---------------------------------------------------------------------------


def test_run_id_validation() -> None:
    assert validate_trial_run_id(RUN_ID) == RUN_ID
    for bad in ("", "abc", RUN_ID.upper(), RUN_ID[:-1] + "g", "../" + RUN_ID[:29], RUN_ID + "0", 123):
        with pytest.raises(Trial1b0Error) as exc:
            validate_trial_run_id(bad)
        assert exc.value.code == "INVALID_TRIAL_RUN_ID"


def test_pinned_cli_artifact_rejects_latest_macos_and_mode_mix() -> None:
    art_b = _sample_artifact(mode="mode_b_loopback_uds", loopback_port=18443)
    assert art_b.to_dict()["linux_arch"] == "x86_64"

    art_a = _sample_artifact(mode="mode_a_uds", loopback_port=None)
    assert art_a.to_dict()["transport_mode"] == "mode_a_uds"

    # Reject floating/latest version
    with pytest.raises(Trial1b0Error, match="FLOATING_CLI_VERSION"):
        PinnedCliArtifact(**{**art_b.to_dict(), "cli_version": "latest"}).validate()

    # Reject macOS / Darwin architecture
    with pytest.raises(Trial1b0Error, match="INVALID_LINUX_ARCH"):
        PinnedCliArtifact(**{**art_b.to_dict(), "linux_arch": "darwin-arm64"}).validate()

    # Reject bad SHA-256
    with pytest.raises(Trial1b0Error, match="INVALID_BINARY_SHA256"):
        PinnedCliArtifact(**{**art_b.to_dict(), "binary_sha256": "deadbeef"}).validate()

    # Reject Mode A with loopback_port
    with pytest.raises(Trial1b0Error, match="MODE_A_FORBIDS_LOOPBACK_PORT"):
        _sample_artifact(mode="mode_a_uds", loopback_port=18443).validate()

    # Reject Mode B without loopback_port
    with pytest.raises(Trial1b0Error, match="INVALID_LOOPBACK_PORT"):
        _sample_artifact(mode="mode_b_loopback_uds", loopback_port=None).validate()


def test_codex_argv_contract_strict_stdin_only() -> None:
    argv = build_codex_exec_argv(model_id=PINNED_MODEL)
    assert argv[-1] == "-"
    assert "--sandbox" in argv and "read-only" in argv
    validate_codex_exec_argv(argv, real_account_labels=("acct_alpha",))

    # Reject prompt text appended instead of '-'
    with pytest.raises(Trial1b0Error, match="INVALID_CLI_ARGV"):
        validate_codex_exec_argv((*argv[:-1], "explain my AAPL position"))

    # Length is checked first. Replace a token to exercise the forbidden flag check.
    validate_codex_exec_argv(build_codex_exec_argv())
    bypass = "--dangerously-bypass-approvals-and-sandbox"
    with pytest.raises(Trial1b0Error, match="INVALID_CLI_ARGV"):
        validate_codex_exec_argv((*argv[:-1], bypass, "-"))
    with pytest.raises(Trial1b0Error, match="FORBIDDEN_CLI_FLAG"):
        validate_codex_exec_argv((*argv[:2], bypass, *argv[3:]))

    # Reject floating model id
    with pytest.raises(Trial1b0Error, match="INVALID_MODEL_ID"):
        build_codex_exec_argv(model_id="gpt-latest")


def test_systemd_templates_mode_a_and_mode_b_mutually_exclusive() -> None:
    slice_limits, worker_limits = _sample_limits()

    slice_text = render_om_analysis_slice_unit(slice_limits)
    validate_rendered_slice_unit(slice_text, worker_limits=worker_limits)

    unit_a = render_om_analysis_service_unit(transport_mode="mode_a_uds", limits=worker_limits)
    parsed_a = validate_rendered_service_unit(unit_a, expected_mode="mode_a_uds")
    assert parsed_a["RestrictAddressFamilies"] == ["AF_UNIX"]
    assert parsed_a["IPAddressDeny"] == ["any"]
    assert "IPAddressAllow" not in parsed_a
    assert "PrivateNetwork=yes" in unit_a
    assert "ProtectProc=invisible" in unit_a
    assert "ProcSubset=pid" in unit_a

    unit_b = render_om_analysis_service_unit(
        transport_mode="mode_b_loopback_uds",
        limits=worker_limits,
        loopback_port=18443,
    )
    parsed_b = validate_rendered_service_unit(unit_b, expected_mode="mode_b_loopback_uds")
    assert parsed_b["RestrictAddressFamilies"] == ["AF_UNIX AF_INET"]
    assert parsed_b["IPAddressDeny"] == ["any"]
    assert parsed_b["IPAddressAllow"] == ["localhost"]
    assert "--loopback-port 18443" in parsed_b["ExecStart"][0]

    # Mutual exclusion: Mode A unit fails Mode B validation and vice versa
    with pytest.raises(Trial1b0Error, match="MODE_B_NETWORK_VIOLATION"):
        validate_rendered_service_unit(unit_a, expected_mode="mode_b_loopback_uds")
    with pytest.raises(Trial1b0Error, match="MODE_A_NETWORK_VIOLATION"):
        validate_rendered_service_unit(unit_b, expected_mode="mode_a_uds")

    # Reject unresolved @...@ placeholder
    with pytest.raises(Trial1b0Error, match="UNRESOLVED_TEMPLATE_PLACEHOLDER"):
        validate_rendered_service_unit(unit_b.replace("768M", "@WORKER_HIGH@"), expected_mode="mode_b_loopback_uds")

    # Reject MemoryHigh >= MemoryMax
    with pytest.raises(Trial1b0Error, match="INVALID_RESOURCE_LIMIT"):
        SandboxResourceLimits(
            file_max="16M", memory_high="1G", memory_max="1G", cpu_quota="100%", tasks_max=64
        ).validate()

    # Reject worker exceeding slice bounds
    with pytest.raises(Trial1b0Error, match="WORKER_EXCEEDS_SLICE"):
        tight_slice = SliceResourceLimits(memory_high="512M", memory_max="768M", cpu_quota="100%", tasks_max=64)
        tight_slice.validate(worker=worker_limits)

    # Reject AF_INET6 or external IPAddressAllow injection
    tampered_ipv6 = unit_b.replace("RestrictAddressFamilies=AF_UNIX AF_INET", "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6")
    with pytest.raises(Trial1b0Error, match="MODE_B_NETWORK_VIOLATION"):
        validate_rendered_service_unit(tampered_ipv6, expected_mode="mode_b_loopback_uds")

    tampered_ip = unit_b.replace("IPAddressAllow=localhost", "IPAddressAllow=any")
    with pytest.raises(Trial1b0Error, match="MODE_B_NETWORK_VIOLATION"):
        validate_rendered_service_unit(tampered_ip, expected_mode="mode_b_loopback_uds")

    # Reject LoadCredentialEncrypted inside worker unit (secrets belong ONLY in proxy!)
    tampered_cred = unit_b + "LoadCredentialEncrypted=om-analysis-model-key:/etc/credstore/key\n"
    with pytest.raises(Trial1b0Error, match="FORBIDDEN_UNIT_DIRECTIVE"):
        validate_rendered_service_unit(tampered_cred, expected_mode="mode_b_loopback_uds")


# ---------------------------------------------------------------------------
# 2. Result Schema (om.analysis.result.v1) & 3 Canonical Fixtures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["normal", "with_gaps", "empty_findings"])
def test_result_v1_schema_accepts_three_canonical_fixtures(case: str) -> None:
    assert ANALYSIS_RESULT_V1_SCHEMA["additionalProperties"] is False
    payload = _fixture_result(case)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    validated = parse_and_validate_result_v1_bytes(
        raw,
        expected_run_id=RUN_ID,
        expected_kind="weekly",
        expected_scope=SCOPE_US_A,
        expected_snapshot_sha256=canonical_json_sha256(_snapshot(case)),
        real_account_labels=("acct_alpha", "acct_beta"),
    )
    assert validated["schema_version"] == ANALYSIS_RESULT_SCHEMA_VERSION
    _assert_fixture_evidence(case, validated)


def test_fixture_cannot_borrow_summary_count_or_change_unit() -> None:
    result = _fixture_result("normal")
    refs = result["findings"][0]["evidence_refs"]
    count = refs.pop()
    with pytest.raises(AssertionError):
        _assert_fixture_evidence("normal", result)
    refs.append({**count, "unit": "USD"})
    with pytest.raises(AssertionError):
        _assert_fixture_evidence("normal", result)


def test_result_v1_schema_rejects_violations() -> None:
    # Empty findings without limitations
    bad_empty = _fixture_result("empty_findings")
    bad_empty["limitations"] = []
    with pytest.raises(Trial1b0Error, match="EMPTY_FINDINGS_REQUIRES_LIMITATION"):
        validate_result_v1_payload(bad_empty)

    # Extra unknown key
    bad_extra = _fixture_result("normal")
    bad_extra["extra_field"] = "nope"
    with pytest.raises(Trial1b0Error, match="RESULT_SCHEMA_EXTRA_KEYS"):
        validate_result_v1_payload(bad_extra)

    # Duplicate JSON key
    dup_bytes = b'{"schema_version":"om.analysis.result.v1","schema_version":"om.analysis.result.v1"}'
    with pytest.raises(Trial1b0Error, match="RESULT_JSON_INVALID"):
        parse_and_validate_result_v1_bytes(dup_bytes)

    # Sensitive real account label / control command inside summary blocked by egress_guard
    bad_leak = _fixture_result("normal")
    bad_leak["summary"] = "Account acct_alpha should run /confirm now"
    with pytest.raises(Exception):
        validate_result_v1_payload(bad_leak, real_account_labels=("acct_alpha",))


# ---------------------------------------------------------------------------
# 3. T11 Fake Auth Reverse Proxy & Fake Upstream Enforcement (UDS)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["normal", "with_gaps", "empty_findings"])
@pytest.mark.parametrize("stream_mode", ["json", "sse"])
def test_proxy_happy_path_dummy_terminated_fake_auth_injected_only_at_upstream(
    case: str,
    stream_mode: str,
) -> None:
    result_obj = _fixture_result(case)
    upstream = FakeModelUpstreamServer(
        handler=lambda _req: (
            (200, {"Content-Type": "text/event-stream"}, build_fake_responses_sse(result_obj))
            if stream_mode == "sse"
            else (200, {"Content-Type": "application/json"}, build_fake_responses_json(result_obj))
        )
    )
    up_host, up_port = upstream.start()
    try:
        with _short_uds_dir() as td:
            sock_path = Path(td) / "model.sock"
            input_text = json.dumps(_snapshot(case), separators=(",", ":"))
            instructions = "Analyze weekly option boundary metrics strictly from provided facts."
            auth = TrialProxyRunAuth(
                run_id=RUN_ID,
                epoch=1,
                worker_uid=1001,
                expected_cgroup_suffix=f"om-analysis@{RUN_ID}.service",
                pinned_model=PINNED_MODEL,
                max_requests=1,
                expected_input_sha256=hashlib.sha256(input_text.encode("utf-8")).hexdigest(),
                expected_instructions_sha256=hashlib.sha256(instructions.encode("utf-8")).hexdigest(),
                real_account_labels=("acct_alpha", "acct_beta"),
            )
            proxy = TrialAuthProxyServer(
                socket_path=sock_path,
                run_auth=auth,
                upstream_host=up_host,
                upstream_port=up_port,
                upstream_token=FAKE_UPSTREAM_TOKEN_DEFAULT,
                peer_inspector=lambda _c: PeerIdentity(
                    pid=4242,
                    uid=1001,
                    gid=1001,
                    cgroup=f"0::/omanalysis.slice/om-analysis@{RUN_ID}.service",
                    verified_by_linux_kernel=False,
                ),
            )
            proxy.start()
            try:
                body = json.dumps(
                    {
                        "model": PINNED_MODEL,
                        "instructions": instructions,
                        "input": input_text,
                        "stream": stream_mode == "sse",
                        "store": False,
                    }
                ).encode("utf-8")
                status, hdrs, resp_body = _uds_http_request(
                    sock_path,
                    "POST",
                    "/v1/responses",
                    headers={
                        "Host": "127.0.0.1:18443",
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {DUMMY_API_KEY_PLACEHOLDER}",
                    },
                    body=body,
                )
                assert status == 200
                assert FAKE_UPSTREAM_TOKEN_DEFAULT.encode("utf-8") not in resp_body

                # Verify fake upstream saw exactly 1 call with injected fake upstream token, NEVER 'dummy'
                assert len(upstream.captured_requests) == 1
                cap = upstream.captured_requests[0]
                assert cap.method == "POST"
                assert cap.path == "/v1/responses"
                assert cap.headers["authorization"] == f"Bearer {FAKE_UPSTREAM_TOKEN_DEFAULT}"
                assert DUMMY_API_KEY_PLACEHOLDER not in cap.headers["authorization"]
                assert "tools" not in cap.body_json
                assert cap.headers["accept"] == ("text/event-stream" if stream_mode == "sse" else "application/json")

                # Request count limit R=1: 2nd request must be rejected with 429 and ZERO extra upstream calls
                status2, _, body2 = _uds_http_request(
                    sock_path,
                    "POST",
                    "/v1/responses",
                    headers={
                        "Host": "127.0.0.1:18443",
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {DUMMY_API_KEY_PLACEHOLDER}",
                    },
                    body=body,
                )
                assert status2 == 429
                assert b"PROXY_REQUEST_LIMIT_EXCEEDED" in body2
                assert len(upstream.captured_requests) == 1
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_t11_proxy_rejects_wrong_uid_cgroup_epoch_revoked_and_tampered_requests() -> None:
    upstream = FakeModelUpstreamServer(
        handler=lambda _req: (200, {"Content-Type": "application/json"}, build_fake_responses_json(_fixture_result("normal")))
    )
    up_host, up_port = upstream.start()
    try:
        with _short_uds_dir() as td:
            sock_path = Path(td) / "model.sock"
            current_peer = {
                "val": PeerIdentity(
                    pid=4242,
                    uid=1001,
                    gid=1001,
                    cgroup=f"0::/omanalysis.slice/om-analysis@{RUN_ID}.service",
                    verified_by_linux_kernel=False,
                )
            }
            auth = TrialProxyRunAuth(
                run_id=RUN_ID,
                epoch=2,
                worker_uid=1001,
                expected_cgroup_suffix=f"om-analysis@{RUN_ID}.service",
                pinned_model=PINNED_MODEL,
                max_requests=5,
                real_account_labels=("acct_alpha",),
            )
            proxy = TrialAuthProxyServer(
                socket_path=sock_path,
                run_auth=auth,
                upstream_host=up_host,
                upstream_port=up_port,
                peer_inspector=lambda _c: current_peer["val"],
                expected_epoch_header="X-Trial-Epoch",
            )
            proxy.start()
            try:
                good_headers = {
                    "Host": "127.0.0.1:18443",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {DUMMY_API_KEY_PLACEHOLDER}",
                    "X-Trial-Epoch": "2",
                }
                good_body = json.dumps({"model": PINNED_MODEL, "input": "normal weekly summary"}).encode("utf-8")

                # 1. Wrong UID
                current_peer["val"] = PeerIdentity(4242, 9999, 9999, f"0::/omanalysis.slice/om-analysis@{RUN_ID}.service", False)
                st, _, b = _uds_http_request(sock_path, "POST", "/v1/responses", headers=good_headers, body=good_body)
                assert st == 403 and b"PROXY_PEER_UID_MISMATCH" in b

                # 2. Wrong cgroup (cross-run or host process)
                current_peer["val"] = PeerIdentity(4242, 1001, 1001, "0::/user.slice/other.service", False)
                st, _, b = _uds_http_request(sock_path, "POST", "/v1/responses", headers=good_headers, body=good_body)
                assert st == 403 and b"PROXY_PEER_CGROUP_MISMATCH" in b

                for group in (None, "", CGROUP + ".old", CGROUP + "/child", CGROUP.replace("omanalysis", "other")):
                    current_peer["val"] = PeerIdentity(4242, 1001, 1001, group, True)
                    st, _, b = _uds_http_request(sock_path, "POST", "/v1/responses", headers=good_headers, body=good_body)
                    assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_PEER_CGROUP_MISMATCH"
                    assert not upstream.captured_requests

                # Restore valid peer
                current_peer["val"] = PeerIdentity(4242, 1001, 1001, f"0::/omanalysis.slice/om-analysis@{RUN_ID}.service", False)

                # 3. Wrong epoch
                st, _, b = _uds_http_request(
                    sock_path, "POST", "/v1/responses", headers={**good_headers, "X-Trial-Epoch": "1"}, body=good_body
                )
                assert st == 403 and b"PROXY_EPOCH_MISMATCH" in b

                # No client epoch header can authorize a stale listener.
                auth.epoch += 1
                st, _, b = _uds_http_request(
                    sock_path, "POST", "/v1/responses",
                    headers={k: v for k, v in good_headers.items() if k != "X-Trial-Epoch"}, body=good_body,
                )
                assert st == 403 and json.loads(b)["error"]["code"] == "PROXY_EPOCH_MISMATCH"
                auth.epoch -= 1

                # 4. Tampered Host
                st, _, b = _uds_http_request(
                    sock_path, "POST", "/v1/responses", headers={**good_headers, "Host": "evil.example.com"}, body=good_body
                )
                assert st == 403 and b"PROXY_HOST_MISMATCH" in b

                # 5. CONNECT & non-POST methods
                st, _, b = _uds_http_request(sock_path, "CONNECT", "api.openai.com:443", headers=good_headers)
                assert st == 405 and b"PROXY_CONNECT_FORBIDDEN" in b
                st, _, b = _uds_http_request(sock_path, "GET", "/v1/responses", headers=good_headers)
                assert st == 405 and b"PROXY_METHOD_FORBIDDEN" in b

                # 6. Wrong path & absolute URI
                st, _, b = _uds_http_request(sock_path, "POST", "/v1/chat/completions", headers=good_headers, body=good_body)
                assert st == 403 and b"PROXY_PATH_FORBIDDEN" in b
                st, _, b = _uds_http_request(sock_path, "POST", "http://169.254.169.254/latest/meta-data", headers=good_headers, body=good_body)
                assert st == 403 and b"PROXY_PATH_FORBIDDEN" in b

                # 7. Tampered model
                bad_model = json.dumps({"model": "gpt-other", "input": "hi"}).encode("utf-8")
                st, _, b = _uds_http_request(sock_path, "POST", "/v1/responses", headers=good_headers, body=bad_model)
                assert st == 403 and b"PROXY_MODEL_MISMATCH" in b

                # 8. Forbidden tools / previous_response_id / store=true / unknown field
                for bad_payload, code in (
                    ({"model": PINNED_MODEL, "input": "hi", "tools": [{"type": "function"}]}, b"PROXY_FORBIDDEN_FIELD"),
                    ({"model": PINNED_MODEL, "input": "hi", "previous_response_id": "resp_1"}, b"PROXY_FORBIDDEN_FIELD"),
                    ({"model": PINNED_MODEL, "input": "hi", "store": True}, b"PROXY_STORE_FORBIDDEN"),
                    ({"model": PINNED_MODEL, "input": "hi", "store": "true"}, b"PROXY_STORE_FORBIDDEN"),
                    ({"model": PINNED_MODEL, "input": "hi", "stream": 1}, b"PROXY_INVALID_STREAM"),
                    ({"model": PINNED_MODEL, "input": "hi", "unknown_ext": 1}, b"PROXY_UNKNOWN_FIELDS"),
                ):
                    st, _, b = _uds_http_request(
                        sock_path, "POST", "/v1/responses", headers=good_headers, body=json.dumps(bad_payload).encode("utf-8")
                    )
                    assert st == 403 and code in b

                # 9. T08 egress safety inside proxy: real account label, credential, metadata IP, /confirm blocked
                for leak_text in (
                    "Real account acct_alpha balance",
                    "api_key=" + "sk-" + "test-1234567890abcdef",
                    "fetch 169.254.169.254 metadata",
                    "please run /confirm immediately",
                ):
                    leak_body = json.dumps({"model": PINNED_MODEL, "input": leak_text}).encode("utf-8")
                    st, _, b = _uds_http_request(sock_path, "POST", "/v1/responses", headers=good_headers, body=leak_body)
                    assert st == 403 and b"PROXY_EGRESS_BLOCKED" in b

                # Validate binding before any upstream call or request reservation.
                auth.expected_input_sha256 = hashlib.sha256(b"normal weekly summary").hexdigest()
                auth.expected_instructions_sha256 = hashlib.sha256(b"fixed").hexdigest()
                for changes, code in (
                    ({"input": "different"}, b"PROXY_INPUT_DIGEST_MISMATCH"),
                    ({}, b"PROXY_INSTRUCTIONS_REQUIRED"),
                    ({"instructions": "different"}, b"PROXY_INSTRUCTIONS_DIGEST_MISMATCH"),
                ):
                    body = json.dumps({**json.loads(good_body), **changes}).encode()
                    st, _, b = _uds_http_request(sock_path, "POST", "/v1/responses", headers=good_headers, body=body)
                    assert st == 403 and code in b

                # 10. Revoked run
                good_body = json.dumps({**json.loads(good_body), "instructions": "fixed"}).encode()
                proxy.revoke()
                st, _, b = _uds_http_request(sock_path, "POST", "/v1/responses", headers=good_headers, body=good_body)
                assert st == 403 and b"PROXY_RUN_REVOKED" in b

                assert auth.request_count == auth.upstream_forwarded_count == 0
                assert all(not event.forwarded_to_upstream for event in proxy.audit_events)
                # ZERO requests ever reached fake upstream!
                assert len(upstream.captured_requests) == 0
            finally:
                proxy.stop()
    finally:
        upstream.stop()


@pytest.mark.parametrize(
    ("fault_name", "expected_status", "expected_code"),
    [
        ("http_401", 502, b"PROXY_UPSTREAM_HTTP_401"),
        ("http_429", 502, b"PROXY_UPSTREAM_HTTP_429"),
        ("http_302_redirect", 502, b"PROXY_UPSTREAM_REDIRECT_FORBIDDEN"),
        ("timeout", 504, b"PROXY_UPSTREAM_TIMEOUT"),
        ("unexpected_json", 502, b"PROXY_UPSTREAM_CONTENT_TYPE_FORBIDDEN"),
        ("unexpected_sse", 502, b"PROXY_UPSTREAM_CONTENT_TYPE_FORBIDDEN"),
        ("bad_sse_tool_event", 502, b"PROXY_SSE_TOOL_EVENT_FORBIDDEN"),
        ("bad_sse_error_frame", 502, b"PROXY_SSE_ERROR_FRAME"),
        ("duplicate_sse", 502, b"PROXY_SSE_AFTER_TERMINAL"),
        ("changed_delta", 502, b"PROXY_SSE_TEXT_MISMATCH"),
        ("changed_terminal", 502, b"PROXY_SSE_TEXT_MISMATCH"),
        ("late_delta", 502, b"PROXY_SSE_AFTER_TERMINAL"),
        ("bad_sse_missing_completed", 502, b"PROXY_SSE_MISSING_TERMINAL"),
        ("bad_sse_malformed_line", 502, b"PROXY_BAD_SSE_LINE"),
        ("bad_json_tool_output", 502, b"PROXY_UPSTREAM_TOOL_OUTPUT_FORBIDDEN"),
        ("bad_response_leak", 502, b"PROXY_RESPONSE_EGRESS_BLOCKED"),
    ],
)
def test_t11_proxy_upstream_fault_injection_zero_retry_no_partial_answer(
    fault_name: str,
    expected_status: int,
    expected_code: bytes,
) -> None:
    def _fault_handler(_req: Any) -> tuple[int, dict[str, str], bytes]:
        if fault_name == "http_401":
            return 401, {"Content-Type": "application/json"}, b'{"error":"unauthorized"}'
        if fault_name == "http_429":
            return 429, {"Content-Type": "application/json"}, b'{"error":"rate_limited"}'
        if fault_name == "http_302_redirect":
            return 302, {"Location": "https://evil.example.com/v1/responses"}, b""
        if fault_name == "timeout":
            time.sleep(0.5)
            return 200, {"Content-Type": "application/json"}, build_fake_responses_json(_fixture_result("normal"))
        if fault_name == "unexpected_json":
            return 200, {"Content-Type": "application/json"}, build_fake_responses_json(_fixture_result("normal"))
        if fault_name == "unexpected_sse":
            return 200, {"Content-Type": "text/event-stream"}, build_fake_responses_sse(_fixture_result("normal"))
        if fault_name == "bad_sse_tool_event":
            sse = (
                'event: response.output_item.added\n'
                'data: {"type":"response.output_item.added","item":{"type":"function_call","name":"shell"}}\n\n'
                'event: response.completed\n'
                'data: {"type":"response.completed","response":{"status":"completed","output":[]}}\n\n'
            ).encode("utf-8")
            return 200, {"Content-Type": "text/event-stream"}, sse
        if fault_name == "bad_sse_error_frame":
            sse = b'event: error\ndata: {"type":"error","error":{"message":"boom"}}\n\n'
            return 200, {"Content-Type": "text/event-stream"}, sse
        if fault_name in {"changed_delta", "changed_terminal"}:
            stream = build_fake_responses_sse({"summary": "original"})
            head, marker, tail = stream.rpartition(b"original") if fault_name == "changed_terminal" else stream.partition(b"original")
            assert marker
            return 200, {"Content-Type": "text/event-stream"}, head + b"partial text" + tail
        if fault_name in {"duplicate_sse", "late_delta"}:
            stream = build_fake_responses_sse(_fixture_result("normal"))
            tail = stream if fault_name == "duplicate_sse" else b'data: {"type":"response.output_text.delta","delta":"partial text"}\n\n'
            return 200, {"Content-Type": "text/event-stream"}, stream + tail
        if fault_name == "bad_sse_missing_completed":
            sse = (
                'event: response.output_text.delta\n'
                'data: {"type":"response.output_text.delta","delta":"partial text"}\n\n'
            ).encode("utf-8")
            return 200, {"Content-Type": "text/event-stream"}, sse
        if fault_name == "bad_sse_malformed_line":
            return 200, {"Content-Type": "text/event-stream"}, b"garbage-not-sse\n\n"
        if fault_name == "bad_json_tool_output":
            bad_json = json.dumps(
                {
                    "id": "resp_bad",
                    "status": "completed",
                    "output": [{"type": "function_call", "name": "exec_cmd"}],
                }
            ).encode("utf-8")
            return 200, {"Content-Type": "application/json"}, bad_json
        if fault_name == "bad_response_leak":
            leaked = _fixture_result("normal")
            leaked["summary"] = "Leaked real account acct_alpha data"
            return 200, {"Content-Type": "application/json"}, build_fake_responses_json(leaked)
        raise AssertionError(fault_name)

    upstream = FakeModelUpstreamServer(handler=_fault_handler)
    up_host, up_port = upstream.start()
    try:
        with _short_uds_dir() as td:
            sock_path = Path(td) / "model.sock"
            auth = TrialProxyRunAuth(
                run_id=RUN_ID,
                epoch=1,
                worker_uid=1001,
                expected_cgroup_suffix=f"om-analysis@{RUN_ID}.service",
                pinned_model=PINNED_MODEL,
                max_requests=1,
                real_account_labels=("acct_alpha",),
            )
            proxy = TrialAuthProxyServer(
                socket_path=sock_path,
                run_auth=auth,
                upstream_host=up_host,
                upstream_port=up_port,
                upstream_timeout_sec=0.15 if fault_name == "timeout" else 3.0,
                peer_inspector=lambda _c: PeerIdentity(1, 1001, 1001, f"0::/omanalysis.slice/om-analysis@{RUN_ID}.service", False),
            )
            proxy.start()
            try:
                stream = fault_name.startswith("bad_sse_") or fault_name in {
                    "duplicate_sse", "late_delta", "changed_delta", "changed_terminal", "unexpected_json",
                }
                body = json.dumps({
                    "model": PINNED_MODEL, "input": "normal weekly summary", "stream": stream, "store": False,
                }).encode("utf-8")
                status, _, resp_body = _uds_http_request(
                    sock_path,
                    "POST",
                    "/v1/responses",
                    headers={
                        "Host": "127.0.0.1:18443",
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {DUMMY_API_KEY_PLACEHOLDER}",
                    },
                    body=body,
                )
                assert status == expected_status
                assert expected_code in resp_body
                assert RUN_ID.encode() not in resp_body
                assert b"partial text" not in resp_body
                assert FAKE_UPSTREAM_TOKEN_DEFAULT.encode("utf-8") not in resp_body
                # Zero retries: fake upstream received strictly 1 call
                assert len(upstream.captured_requests) == 1
            finally:
                proxy.stop()
    finally:
        upstream.stop()


# ---------------------------------------------------------------------------
# 4. Mode B Adapter End-to-End with Offline Stub CLI Subprocess
# ---------------------------------------------------------------------------


def _write_offline_stub_cli(script_path: Path) -> None:
    """Write a minimal offline Python stub simulating a CLI reading stdin and calling OPENAI_BASE_URL."""
    script_path.write_text(
        textwrap.dedent(
            """\
            import json, os, sys, time, urllib.request, urllib.error
            from pathlib import Path

            mode = sys.argv[1]
            out_path = Path(sys.argv[2])
            model_id = sys.argv[3]

            # Assert clean stripped environment (no host secrets inherited)
            assert os.environ.get("OM_HOST_SECRET_CANARY") is None, "host env leaked!"
            assert os.environ.get("OPENAI_API_KEY") == "dummy"
            base_url = os.environ["OPENAI_BASE_URL"]

            stdin_data = sys.stdin.read()
            if mode == "sleep":
                time.sleep(5.0)
                sys.exit(0)
            if mode == "leave_session_file":
                (Path(os.environ["HOME"]) / ".codex_history.json").write_text("leaked", encoding="utf-8")
            if mode == "write_symlink":
                target = Path(os.environ["TMPDIR"]) / "real_target.json"
                target.write_text("{}", encoding="utf-8")
                out_path.symlink_to(target)
                sys.exit(0)
            if mode == "write_symlink_to_existing":
                out_path.symlink_to(Path(sys.argv[4]))
                sys.exit(0)

            req_body = json.dumps({
                "model": model_id,
                "input": stdin_data,
                "stream": mode == "sse",
                "store": False,
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/responses",
                data=req_body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    raw = resp.read().decode("utf-8")
                    if mode == "sse":
                        frames = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
                        assert frames[-1]["type"] == "response.completed"
                        envelope = frames[-1]["response"]
                    else:
                        envelope = json.loads(raw)
            except urllib.error.HTTPError:
                sys.exit(2)
            except Exception:
                sys.exit(3)

            text_out = envelope["output"][0]["content"][0]["text"]
            if mode == "substitute":
                text_out = json.dumps({**json.loads(text_out), "summary": "Different result."})
            if mode == "retry":
                try:
                    urllib.request.urlopen(req, timeout=5.0).close()
                except urllib.error.HTTPError as exc:
                    assert exc.code == 429
            out_path.write_text(text_out, encoding="utf-8")
            """
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(("case", "mode"), [
    ("normal", "normal"), ("with_gaps", "normal"), ("empty_findings", "normal"),
    ("normal", "sse"), ("with_gaps", "sse"), ("empty_findings", "sse"),
    ("normal", "substitute"), ("normal", "retry"),
])
def test_mode_b_adapter_end_to_end_three_fixtures(case: str, mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OM_HOST_SECRET_CANARY", "must-never-enter-child")
    result_obj = _fixture_result(case)
    upstream = FakeModelUpstreamServer(
        handler=lambda req: (
            (200, {"Content-Type": "text/event-stream"}, build_fake_responses_sse(result_obj))
            if req.body_json["stream"] else
            (200, {"Content-Type": "application/json"}, build_fake_responses_json(result_obj))
        )
    )
    up_host, up_port = upstream.start()
    try:
        with _short_uds_dir() as td:
            tdp = Path(td)
            sock_path = tdp / "model.sock"
            input_path = tdp / "input" / "request.json"
            input_path.parent.mkdir(parents=True, exist_ok=True)
            input_text = json.dumps(_snapshot(case))
            input_path.write_text(input_text, encoding="utf-8")
            output_path = tdp / "output" / "result.json"
            stub_cli = tdp / "stub_cli.py"
            _write_offline_stub_cli(stub_cli)

            auth = TrialProxyRunAuth(
                run_id=RUN_ID,
                epoch=1,
                worker_uid=os.getuid(),
                expected_cgroup_suffix=f"om-analysis@{RUN_ID}.service",
                pinned_model=PINNED_MODEL,
                max_requests=1,
                expected_input_sha256=hashlib.sha256(input_text.encode("utf-8")).hexdigest(),
                real_account_labels=("acct_alpha",),
            )
            proxy = TrialAuthProxyServer(
                socket_path=sock_path,
                run_auth=auth,
                upstream_host=up_host,
                upstream_port=up_port,
                peer_inspector=lambda _c: PeerIdentity(os.getpid(), os.getuid(), os.getgid(), CGROUP, False),
            )
            proxy.start()
            try:
                outcome = run_mode_b_adapter_trial(
                    input_path=input_path,
                    output_path=output_path,
                    socket_path=sock_path,
                    child_argv=[sys.executable, str(stub_cli), mode, str(output_path), PINNED_MODEL],
                    trial_proxy=proxy,
                    expected_run_id=RUN_ID,
                    expected_kind="weekly",
                    expected_scope=SCOPE_US_A,
                    expected_snapshot_sha256=canonical_json_sha256(_snapshot(case)),
                    real_account_labels=("acct_alpha",),
                )
                if mode not in {"normal", "sse"}:
                    assert not outcome.ok and outcome.child_exit_code == 0 and outcome.result_payload is None
                    assert outcome.reason_code == "ADAPTER_UNVERIFIED_EXCHANGE"
                    assert outcome.bridge_forwarded_requests == (2 if mode == "retry" else 1)
                    assert len(upstream.captured_requests) == 1
                    return
                assert outcome.ok is True
                assert outcome.reason_code == "OK"
                assert outcome.child_exit_code == 0
                assert outcome.timed_out is False
                assert outcome.unexpected_new_files == ()
                assert outcome.bridge_forwarded_requests == 1
                assert outcome.result_payload == result_obj
                _assert_fixture_evidence(case, outcome.result_payload)
                assert len(upstream.captured_requests) == 1
                assert upstream.captured_requests[0].headers["authorization"] == f"Bearer {FAKE_UPSTREAM_TOKEN_DEFAULT}"
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_mode_b_rejects_preexisting_result_and_fresh_result_without_request(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_text(json.dumps(_fixture_result("normal")))
    out = tmp_path / "old" / "result.json"
    out.parent.mkdir()
    out.write_bytes(source.read_bytes())
    with pytest.raises(Trial1b0Error, match="ADAPTER_OUTPUT_NOT_EMPTY"):
        run_mode_b_adapter_trial(
            input_path=source, output_path=out, socket_path=tmp_path / "missing",
            child_argv=[sys.executable, "-c", "pass"],
        )
    assert out.read_bytes() == source.read_bytes()
    fresh = run_mode_b_adapter_trial(
        input_path=source, output_path=tmp_path / "new" / "result.json", socket_path=tmp_path / "missing",
        child_argv=[sys.executable, "-c", "import sys; open('result.json','wb').write(sys.stdin.buffer.read())"],
    )
    assert not fresh.ok and fresh.child_exit_code == 0 and fresh.bridge_forwarded_requests == 0
    assert fresh.reason_code == "ADAPTER_UNVERIFIED_EXCHANGE" and fresh.result_payload is None


def test_mode_b_adapter_detects_timeout_leftover_session_symlink_and_disconnected_proxy() -> None:
    upstream = FakeModelUpstreamServer(
        handler=lambda _req: (200, {"Content-Type": "application/json"}, build_fake_responses_json(_fixture_result("normal")))
    )
    up_host, up_port = upstream.start()
    try:
        with _short_uds_dir() as td:
            tdp = Path(td)
            sock_path = tdp / "model.sock"
            input_path = tdp / "request.json"
            input_path.write_text('{"prompt":"safe"}', encoding="utf-8")
            stub_cli = tdp / "stub_cli.py"
            _write_offline_stub_cli(stub_cli)

            # 1. Disconnected proxy (socket does not exist): must fail cleanly with zero upstream calls
            out1 = tdp / "out1" / "result.json"
            res_disc = run_mode_b_adapter_trial(
                input_path=input_path,
                output_path=out1,
                socket_path=sock_path,
                child_argv=[sys.executable, str(stub_cli), "normal", str(out1), PINNED_MODEL],
            )
            assert res_disc.ok is False
            assert res_disc.reason_code == "ADAPTER_CHILD_NONZERO_EXIT"
            assert len(upstream.captured_requests) == 0

            # Start proxy for remaining checks
            auth = TrialProxyRunAuth(
                run_id=RUN_ID,
                epoch=1,
                worker_uid=os.getuid(),
                expected_cgroup_suffix=f"om-analysis@{RUN_ID}.service",
                pinned_model=PINNED_MODEL,
                max_requests=5,
            )
            proxy = TrialAuthProxyServer(
                socket_path=sock_path,
                run_auth=auth,
                upstream_host=up_host,
                upstream_port=up_port,
                peer_inspector=lambda _c: PeerIdentity(os.getpid(), os.getuid(), os.getgid(), CGROUP, False),
            )
            proxy.start()
            try:
                # 2. Timeout kills child process group
                out2 = tdp / "out2" / "result.json"
                res_to = run_mode_b_adapter_trial(
                    input_path=input_path,
                    output_path=out2,
                    socket_path=sock_path,
                    child_argv=[sys.executable, str(stub_cli), "sleep", str(out2), PINNED_MODEL],
                    timeout_sec=0.25,
                    kill_grace_sec=0.2,
                )
                assert res_to.ok is False
                assert res_to.timed_out is True
                assert res_to.reason_code == "ADAPTER_CHILD_TIMEOUT"

                # 3. Leftover session/history file in temp HOME detected by file-diff audit
                out3 = tdp / "out3" / "result.json"
                res_dirty = run_mode_b_adapter_trial(
                    input_path=input_path,
                    output_path=out3,
                    socket_path=sock_path,
                    child_argv=[sys.executable, str(stub_cli), "leave_session_file", str(out3), PINNED_MODEL],
                )
                assert res_dirty.ok is False
                assert res_dirty.reason_code == "ADAPTER_UNEXPECTED_FILES_WRITTEN"
                assert "home/.codex_history.json" in res_dirty.unexpected_new_files

                # 4. Symlink output file rejected without following (directly hits O_NOFOLLOW)
                out4 = tdp / "out4" / "result.json"
                res_sym = run_mode_b_adapter_trial(
                    input_path=input_path,
                    output_path=out4,
                    socket_path=sock_path,
                    child_argv=[sys.executable, str(stub_cli), "write_symlink_to_existing", str(out4), PINNED_MODEL, str(input_path)],
                )
                assert res_sym.ok is False
                assert res_sym.reason_code == "ADAPTER_UNSAFE_FILE"
            finally:
                proxy.stop()
    finally:
        upstream.stop()


def test_proxy_fails_closed_when_linux_peercred_required_on_non_linux() -> None:
    if sys.platform == "linux":
        pytest.skip("Test specifically verifies fail-closed behavior on non-Linux hosts")
    upstream = FakeModelUpstreamServer(
        handler=lambda _req: (200, {"Content-Type": "application/json"}, build_fake_responses_json(_fixture_result("normal")))
    )
    up_host, up_port = upstream.start()
    try:
        with _short_uds_dir() as td:
            sock_path = Path(td) / "model.sock"
            auth = TrialProxyRunAuth(
                run_id=RUN_ID,
                epoch=1,
                worker_uid=os.getuid(),
                expected_cgroup_suffix=f"om-analysis@{RUN_ID}.service",
                pinned_model=PINNED_MODEL,
                max_requests=1,
            )
            proxy = TrialAuthProxyServer(
                socket_path=sock_path,
                run_auth=auth,
                upstream_host=up_host,
                upstream_port=up_port,
                require_linux_peer_check=True,
            )
            proxy.start()
            try:
                body = json.dumps({"model": PINNED_MODEL, "input": "hello"}).encode("utf-8")
                status, _, resp_body = _uds_http_request(
                    sock_path,
                    "POST",
                    "/v1/responses",
                    headers={
                        "Host": "127.0.0.1:18443",
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {DUMMY_API_KEY_PLACEHOLDER}",
                    },
                    body=body,
                )
                assert status == 403
                assert b"PROXY_LINUX_PEERCRED_UNAVAILABLE" in resp_body
                assert len(upstream.captured_requests) == 0
            finally:
                proxy.stop()
    finally:
        upstream.stop()


# ---------------------------------------------------------------------------
# 5. Fail-Closed 1b-0 Gate & Honest Host Preflight Audit (No macOS Faking)
# ---------------------------------------------------------------------------


def test_host_preflight_audit_is_honest_on_macos() -> None:
    audit = audit_host_for_1b0()
    if platform.system() != "Linux":
        assert audit.is_linux is False
        assert audit.ready_for_linux_trial is False
        assert any(b.startswith("BLOCKER_NON_LINUX_HOST:") for b in audit.blockers)
        assert "BLOCKER_SYSTEMD_UNAVAILABLE" in audit.blockers
        assert "BLOCKER_PINNED_LINUX_CODEX_ARTIFACT_MISSING" in audit.blockers

        probe = run_linux_sandbox_self_probe()
        assert probe.is_linux is False
        assert probe.valid_linux_probe is False


def test_1b0_gate_fail_closed_blocks_macos_stub_cli_and_missing_evidence() -> None:
    art = _sample_artifact()

    # 1. Even if someone tries to label all items verified_linux on Darwin, gate MUST block
    fake_darwin_items = [
        Trial1b0EvidenceItem(item_id=req_id, status="verified_linux", summary="claimed on macos")
        for req_id in REQUIRED_EVIDENCE_ITEMS
    ]
    report_darwin = evaluate_1b0_gate(
        execution_os="Darwin",
        used_real_pinned_linux_cli=True,
        artifact=art,
        evidence_items=fake_darwin_items,
    )
    assert report_darwin.ready_for_1b1 is False
    assert report_darwin.verdict == "BLOCKED_1B0_DO_NOT_START_1B1"
    assert "BLOCKER_NON_LINUX_EXECUTION:Darwin" in report_darwin.blockers

    # 2. Protocol-harness-only / stub CLI on Linux still MUST block 1b-1
    stub_items = [
        Trial1b0EvidenceItem(item_id=req_id, status="protocol_harness_only", summary="stub cli test")
        for req_id in REQUIRED_EVIDENCE_ITEMS
    ]
    report_stub = evaluate_1b0_gate(
        execution_os="Linux",
        used_real_pinned_linux_cli=False,
        artifact=art,
        evidence_items=stub_items,
    )
    assert report_stub.ready_for_1b1 is False
    assert "BLOCKER_STUB_OR_UNPINNED_CLI_NOT_ACCEPTABLE" in report_stub.blockers
    assert len(report_stub.protocol_harness_only_items) == len(REQUIRED_EVIDENCE_ITEMS)

    # 3. Missing any single evidence item MUST block 1b-1
    partial_items = [
        Trial1b0EvidenceItem(item_id=req_id, status="verified_linux", summary="real linux run")
        for req_id in REQUIRED_EVIDENCE_ITEMS[:-1]
    ]
    report_partial = evaluate_1b0_gate(
        execution_os="Linux",
        used_real_pinned_linux_cli=True,
        artifact=art,
        evidence_items=partial_items,
    )
    assert report_partial.ready_for_1b1 is False
    assert REQUIRED_EVIDENCE_ITEMS[-1] in report_partial.blocked_or_missing_items

    # 4. Complete declarations still lack trusted trial evidence.
    full_linux_items = [
        Trial1b0EvidenceItem(item_id=req_id, status="verified_linux", summary="verified on isolated Linux systemd host")
        for req_id in REQUIRED_EVIDENCE_ITEMS
    ]
    claimed = evaluate_1b0_gate(
        execution_os="Linux",
        used_real_pinned_linux_cli=True,
        artifact=art,
        evidence_items=full_linux_items,
    )
    assert not claimed.ready_for_1b1 and not claimed.used_real_pinned_linux_cli
    assert claimed.verdict == "BLOCKED_1B0_DO_NOT_START_1B1"
    assert "BLOCKER_MISSING_TRUSTED_LINUX_TRIAL_RECORD" in claimed.blockers
    assert claimed.verified_items == ()
    assert claimed.blocked_or_missing_items == REQUIRED_EVIDENCE_ITEMS


def test_preflight_checks_both_file_digests_and_elf_arch_without_execution(tmp_path: Path) -> None:
    binary, image = tmp_path / "synthetic", tmp_path / "image"
    binary.write_bytes(b"\x7fELF\x02\x01".ljust(18, b"\0") + b"\x3e\0" + bytes(44))
    image.write_bytes(b"synthetic image")
    pin = replace(_sample_artifact(), binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                  rootfs_image_sha256=hashlib.sha256(image.read_bytes()).hexdigest())

    def audit(spec: PinnedCliArtifact):
        return audit_host_for_1b0(artifact=spec, pinned_linux_cli_path=binary, pinned_linux_rootfs_path=image)

    matching = audit(pin)
    assert matching.pinned_linux_cli_present and matching.pinned_linux_rootfs_present
    assert not audit(replace(pin, linux_arch="aarch64")).pinned_linux_cli_present
    assert not audit(replace(pin, binary_sha256=BIN_SHA)).pinned_linux_cli_present
    assert not audit(replace(pin, rootfs_image_sha256=ROOTFS_SHA)).pinned_linux_rootfs_present
    assert not audit_host_for_1b0(pinned_linux_cli_path=binary, pinned_linux_rootfs_path=image).ready_for_linux_trial


def test_input_probe_distinguishes_missing_and_readonly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = []
    assert not evidence_gate._probe_read_only_input(tmp_path / "missing", notes)
    assert notes == [f"INPUT_WRITE_INCONCLUSIVE:{errno.ENOENT}"]

    def readonly(*args):
        raise OSError(errno.EROFS, "read-only fixture")

    monkeypatch.setattr(Path, "open", readonly)
    assert evidence_gate._probe_read_only_input(tmp_path, [])


def test_socket_probe_reports_observations_without_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import MagicMock

    factory = MagicMock(side_effect=PermissionError(errno.EPERM, "denied"))
    monkeypatch.setattr(socket, "socket", factory)
    assert evidence_gate._observe_tcp("fixture", 1) == "SOCKET:PermissionError:EPERM"
    factory.side_effect = None
    connect = factory.return_value.__enter__.return_value.connect
    connect.side_effect = [TimeoutError(), ConnectionRefusedError(errno.ECONNREFUSED, "refused"), None]
    assert evidence_gate._observe_tcp("fixture", 1).startswith("CONNECT:TimeoutError:")
    assert evidence_gate._observe_tcp("fixture", 1) == "CONNECT:ConnectionRefusedError:ECONNREFUSED"
    assert evidence_gate._observe_tcp("fixture", 1) == "UNEXPECTED_CONNECT_SUCCESS"


def test_stream_stops_at_invalid_frame_and_enforces_bounds() -> None:
    from io import BytesIO

    auth = TrialProxyRunAuth(RUN_ID, 1, 1001, f"om-analysis@{RUN_ID}.service", PINNED_MODEL)
    valid = build_fake_responses_sse(_fixture_result("normal"))
    source = BytesIO(b'data: {"type":"error"}\n\n' + valid)
    with pytest.raises(Trial1b0Error, match="PROXY_SSE_ERROR_FRAME"):
        fake_proxy._read_validated_sse(source, auth)
    assert source.read() == valid
    for limit, code in (
        ({"max_response_bytes": len(valid) - 1}, "PROXY_RESPONSE_TOO_LARGE"),
        ({"max_sse_frame_bytes": 8}, "PROXY_SSE_FRAME_TOO_LARGE"),
        ({"max_sse_frames": 1}, "PROXY_SSE_FRAME_LIMIT_EXCEEDED"),
    ):
        with pytest.raises(Trial1b0Error, match=code):
            fake_proxy._read_validated_sse(BytesIO(valid), replace(auth, **limit))
    with pytest.raises(Trial1b0Error, match="PROXY_SSE_INCOMPLETE_TERMINAL"):
        fake_proxy._read_validated_sse(BytesIO(valid[:-1]), auth)


def test_egress_guard_single_digit_suffix_matchers_are_linear_and_preserve_semantics() -> None:
    import time

    from src.application.analysis import egress_guard
    from src.application.analysis.contracts import AnalysisExportError

    pad_50k = " " * 50000
    pad_15k = " " * 15000
    t0 = time.perf_counter()

    # Direct O(n) verification on 50k-space suffixes for all 3 linear suffix helpers
    for payload in (
        f"本户{pad_50k}",
        f"账户{pad_50k}",
        f"${pad_50k}",
        f"usd {pad_50k}",
        f"iv:{pad_50k}",
        f"account{pad_50k}",
    ):
        egress_guard._has_explicit_account_left(payload)
        egress_guard._strip_numeric_sign_or_currency_prefix(payload)
        egress_guard._has_business_digit_left(payload)
    assert time.perf_counter() - t0 < 0.5

    for text in (
        f"本户:{pad_50k}5",
        f"账户{pad_50k}5",
        f"账户:{pad_50k}$ {pad_50k}5",
        f"account is{pad_50k}5",
    ):
        with pytest.raises(AnalysisExportError, match="EGRESS_SENSITIVE_LITERAL_BLOCKED"):
            egress_guard.validate_egress_text(
                text,
                field_name="redos_block",
                forbidden_literals=("5",),
                max_length=120000,
            )

    for text in (
        f"${pad_15k}5",
        f"usd {pad_15k}5",
        f"iv:{pad_15k}5",
        f"本户{pad_15k}5%",
    ):
        assert (
            egress_guard.validate_egress_text(
                text,
                field_name="redos_allow",
                forbidden_literals=("5",),
                max_length=40000,
            )
            == text
        )

    for benign_long in (
        f"-----BEGIN{pad_15k}END",
        f"券商号{pad_15k}END",
        f"本户{pad_15k}END",
        f"账户{pad_15k}END",
        f"${pad_15k}END",
        f"usd {pad_15k}END",
        f"iv:{pad_15k}END",
    ):
        assert (
            egress_guard.validate_egress_text(
                benign_long,
                field_name="redos_benign",
                forbidden_literals=("5",),
                max_length=40000,
            )
            == benign_long
        )
    assert time.perf_counter() - t0 < 5.0
