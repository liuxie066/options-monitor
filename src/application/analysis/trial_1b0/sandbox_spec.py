"""Stage 1b-0 offline sandbox specification, systemd template generator, and result schema validator.

Scope boundary (Design v2 §4 & §10):
- Covers ONLY Stage 1b-0 artifacts: pinned Linux CLI metadata, mutually exclusive Mode A / Mode B
  ``om-analysis@.service`` and ``omanalysis.slice`` rendering & static validation, fixed Codex CLI
  invocation argv validation, and the ``om.analysis.result.v1`` JSON Schema used by
  ``--output-schema /schema/result.json`` during offline 1b-0 fixture trials.
- Does NOT implement Stage 1b-1 scheduler/budget SQLite stores or Stage 1c draft commit/renderer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
import re
from typing import Any, Literal

from src.application.analysis.contracts import (
    ALLOWED_ACCOUNT_ALIASES,
    ALLOWED_MARKETS,
    SNAPSHOT_SCHEMA_VERSION,
    format_utc_iso,
    is_sha256_hex,
    load_strict_json_bytes,
    parse_utc_timestamp,
)
from src.application.analysis.egress_guard import validate_egress_payload


ANALYSIS_RESULT_SCHEMA_VERSION = "om.analysis.result.v1"
TRIAL_1B0_RECORD_SCHEMA_VERSION = "om.analysis.trial_1b0_record.v1"
DUMMY_API_KEY_PLACEHOLDER = "dummy"

RUN_ID_32HEX_RE = re.compile(r"^[0-9a-f]{32}$")
PINNED_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z._-]+)?$")
SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{1,127}$")
SYSTEMD_SIZE_RE = re.compile(r"^[1-9][0-9]*(?:[KMG])?$")
SYSTEMD_CPU_QUOTA_RE = re.compile(r"^[1-9][0-9]*%$")
UNRESOLVED_PLACEHOLDER_RE = re.compile(r"@[A-Z0-9_]+@")
FACT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9_%./-]{1,32}$")

ALLOWED_LINUX_ARCHES = frozenset({"x86_64", "aarch64"})
ALLOWED_TRANSPORT_MODES = frozenset({"mode_a_uds", "mode_b_loopback_uds"})
ALLOWED_WIRE_APIS = frozenset({"responses"})
ALLOWED_RESULT_KINDS = frozenset({"weekly", "instant"})

TransportMode = Literal["mode_a_uds", "mode_b_loopback_uds"]


class Trial1b0Error(ValueError):
    """Fail-closed domain error raised for Stage 1b-0 spec, proxy, adapter, or gate violations."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})


def validate_trial_run_id(run_id: Any) -> str:
    """Validate 32-char lowercase hex run_id per v2 §4.2."""
    if not isinstance(run_id, str) or not RUN_ID_32HEX_RE.fullmatch(run_id):
        raise Trial1b0Error(
            "INVALID_TRIAL_RUN_ID",
            "run_id must be exactly 32 lowercase hexadecimal characters",
        )
    return run_id


def parse_systemd_bytes(spec: str) -> int:
    """Parse a positive systemd byte size (integer with optional K/M/G suffix) into bytes."""
    if not isinstance(spec, str) or not SYSTEMD_SIZE_RE.fullmatch(spec):
        raise Trial1b0Error("INVALID_RESOURCE_LIMIT", f"Invalid systemd byte size: {spec!r}")
    multipliers = {"K": 1024, "M": 1024**2, "G": 1024**3}
    if spec[-1] in multipliers:
        return int(spec[:-1]) * multipliers[spec[-1]]
    return int(spec)


def parse_cpu_quota_pct(spec: str) -> int:
    if not isinstance(spec, str) or not SYSTEMD_CPU_QUOTA_RE.fullmatch(spec):
        raise Trial1b0Error("INVALID_RESOURCE_LIMIT", f"Invalid systemd CPUQuota: {spec!r}")
    return int(spec[:-1])


@dataclass(frozen=True)
class PinnedCliArtifact:
    """Immutable pinned Linux CLI + rootfs artifact declaration required by v2 §4.1 & Q2."""

    cli_name: str
    cli_version: str
    linux_arch: str
    binary_sha256: str
    rootfs_image_sha256: str
    transport_mode: TransportMode
    wire_api: str
    model_id: str
    max_requests: int
    max_request_bytes: int
    max_response_bytes: int
    max_sse_frames: int
    provenance_source: str
    approved_by_ref: str
    loopback_port: int | None = None

    def validate(self) -> None:
        if self.cli_name != "codex":
            raise Trial1b0Error("UNAPPROVED_CLI_NAME", f"Expected pinned CLI 'codex', got {self.cli_name!r}")
        if not isinstance(self.cli_version, str) or "latest" in self.cli_version.lower():
            raise Trial1b0Error("FLOATING_CLI_VERSION", "Floating or 'latest' CLI version is prohibited")
        if not PINNED_VERSION_RE.fullmatch(self.cli_version):
            raise Trial1b0Error(
                "INVALID_CLI_VERSION",
                f"CLI version must be an explicit semver pin, got {self.cli_version!r}",
            )
        if self.linux_arch not in ALLOWED_LINUX_ARCHES:
            raise Trial1b0Error(
                "INVALID_LINUX_ARCH",
                f"Only Linux architectures {sorted(ALLOWED_LINUX_ARCHES)} are permitted, got {self.linux_arch!r}",
            )
        if not is_sha256_hex(self.binary_sha256):
            raise Trial1b0Error("INVALID_BINARY_SHA256", "binary_sha256 must be 64 lowercase hex chars")
        if not is_sha256_hex(self.rootfs_image_sha256):
            raise Trial1b0Error("INVALID_ROOTFS_SHA256", "rootfs_image_sha256 must be 64 lowercase hex chars")
        if self.transport_mode not in ALLOWED_TRANSPORT_MODES:
            raise Trial1b0Error("INVALID_TRANSPORT_MODE", f"Unsupported transport_mode: {self.transport_mode!r}")
        if self.wire_api not in ALLOWED_WIRE_APIS:
            raise Trial1b0Error("INVALID_WIRE_API", f"Unsupported wire_api: {self.wire_api!r}")
        if (
            not isinstance(self.model_id, str)
            or not SAFE_MODEL_ID_RE.fullmatch(self.model_id)
            or "latest" in self.model_id.lower()
        ):
            raise Trial1b0Error("INVALID_MODEL_ID", f"model_id must be a fixed identifier, got {self.model_id!r}")
        if not isinstance(self.max_requests, int) or isinstance(self.max_requests, bool) or self.max_requests < 1:
            raise Trial1b0Error("INVALID_MAX_REQUESTS", "max_requests must be a positive integer")
        if (
            not isinstance(self.max_request_bytes, int)
            or isinstance(self.max_request_bytes, bool)
            or self.max_request_bytes < 256
        ):
            raise Trial1b0Error("INVALID_MAX_REQUEST_BYTES", "max_request_bytes must be >= 256")
        if (
            not isinstance(self.max_response_bytes, int)
            or isinstance(self.max_response_bytes, bool)
            or self.max_response_bytes < 256
        ):
            raise Trial1b0Error("INVALID_MAX_RESPONSE_BYTES", "max_response_bytes must be >= 256")
        if (
            not isinstance(self.max_sse_frames, int)
            or isinstance(self.max_sse_frames, bool)
            or self.max_sse_frames < 1
        ):
            raise Trial1b0Error("INVALID_MAX_SSE_FRAMES", "max_sse_frames must be >= 1")
        if not isinstance(self.provenance_source, str) or not self.provenance_source.strip():
            raise Trial1b0Error("MISSING_PROVENANCE_SOURCE", "provenance_source is required")
        if not isinstance(self.approved_by_ref, str) or not self.approved_by_ref.strip():
            raise Trial1b0Error("MISSING_APPROVAL_REF", "approved_by_ref is required")

        if self.transport_mode == "mode_a_uds":
            if self.loopback_port is not None:
                raise Trial1b0Error(
                    "MODE_A_FORBIDS_LOOPBACK_PORT",
                    "Mode A (UDS direct) must not configure loopback_port",
                )
        else:
            if (
                not isinstance(self.loopback_port, int)
                or isinstance(self.loopback_port, bool)
                or not (1024 <= self.loopback_port <= 65535)
            ):
                raise Trial1b0Error(
                    "INVALID_LOOPBACK_PORT",
                    "Mode B requires a fixed unprivileged loopback_port in 1024..65535",
                )

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return {
            "cli_name": self.cli_name,
            "cli_version": self.cli_version,
            "linux_arch": self.linux_arch,
            "binary_sha256": self.binary_sha256,
            "rootfs_image_sha256": self.rootfs_image_sha256,
            "transport_mode": self.transport_mode,
            "wire_api": self.wire_api,
            "model_id": self.model_id,
            "max_requests": self.max_requests,
            "max_request_bytes": self.max_request_bytes,
            "max_response_bytes": self.max_response_bytes,
            "max_sse_frames": self.max_sse_frames,
            "provenance_source": self.provenance_source,
            "approved_by_ref": self.approved_by_ref,
            "loopback_port": self.loopback_port,
        }


@dataclass(frozen=True)
class SandboxResourceLimits:
    """Explicit worker resource bounds replacing @...@ placeholders in v2 §4.3."""

    file_max: str
    memory_high: str
    memory_max: str
    cpu_quota: str
    tasks_max: int
    runtime_max_sec: int = 175
    timeout_stop_sec: int = 5

    def validate(self) -> None:
        file_bytes = parse_systemd_bytes(self.file_max)
        mem_high_bytes = parse_systemd_bytes(self.memory_high)
        mem_max_bytes = parse_systemd_bytes(self.memory_max)
        cpu_pct = parse_cpu_quota_pct(self.cpu_quota)
        if file_bytes < 65536:
            raise Trial1b0Error("INVALID_RESOURCE_LIMIT", "file_max must be at least 65536 bytes")
        if mem_high_bytes >= mem_max_bytes:
            raise Trial1b0Error(
                "INVALID_RESOURCE_LIMIT",
                f"MemoryHigh ({self.memory_high}) must be strictly less than MemoryMax ({self.memory_max})",
            )
        if cpu_pct <= 0:
            raise Trial1b0Error("INVALID_RESOURCE_LIMIT", "CPUQuota must be positive")
        if not isinstance(self.tasks_max, int) or isinstance(self.tasks_max, bool) or self.tasks_max < 4:
            raise Trial1b0Error("INVALID_RESOURCE_LIMIT", "TasksMax must be an integer >= 4")
        if self.runtime_max_sec != 175:
            raise Trial1b0Error("INVALID_TIMEOUT_LIMIT", "RuntimeMaxSec must be fixed at 175s per v2 §4.3/§5.2")
        if self.timeout_stop_sec != 5:
            raise Trial1b0Error("INVALID_TIMEOUT_LIMIT", "TimeoutStopSec must be fixed at 5s per v2 §4.3/§5.2")


@dataclass(frozen=True)
class SliceResourceLimits:
    """Top-level omanalysis.slice resource ceiling per v2 §4.3."""

    memory_high: str
    memory_max: str
    cpu_quota: str
    tasks_max: int

    def validate(self, worker: SandboxResourceLimits | None = None) -> None:
        slice_high = parse_systemd_bytes(self.memory_high)
        slice_max = parse_systemd_bytes(self.memory_max)
        slice_cpu = parse_cpu_quota_pct(self.cpu_quota)
        if slice_high >= slice_max:
            raise Trial1b0Error(
                "INVALID_SLICE_LIMIT",
                f"Slice MemoryHigh ({self.memory_high}) must be strictly less than MemoryMax ({self.memory_max})",
            )
        if not isinstance(self.tasks_max, int) or isinstance(self.tasks_max, bool) or self.tasks_max < 8:
            raise Trial1b0Error("INVALID_SLICE_LIMIT", "Slice TasksMax must be an integer >= 8")
        if worker is not None:
            worker.validate()
            if parse_systemd_bytes(worker.memory_max) > slice_max:
                raise Trial1b0Error("WORKER_EXCEEDS_SLICE", "Worker MemoryMax exceeds slice MemoryMax")
            if parse_systemd_bytes(worker.memory_high) > slice_high:
                raise Trial1b0Error("WORKER_EXCEEDS_SLICE", "Worker MemoryHigh exceeds slice MemoryHigh")
            if parse_cpu_quota_pct(worker.cpu_quota) > slice_cpu:
                raise Trial1b0Error("WORKER_EXCEEDS_SLICE", "Worker CPUQuota exceeds slice CPUQuota")
            if worker.tasks_max > self.tasks_max:
                raise Trial1b0Error("WORKER_EXCEEDS_SLICE", "Worker TasksMax exceeds slice TasksMax")


def build_codex_exec_argv(
    *,
    codex_bin: str = "/bin/codex",
    schema_path: str = "/schema/result.json",
    output_path: str = "/out/result.json",
    model_id: str | None = None,
) -> tuple[str, ...]:
    """Build the pinned single-line non-interactive Codex CLI argv per v2 §4.1.

    Task input is ALWAYS passed via stdin ('-'), never appended to argv.
    """
    if not isinstance(codex_bin, str) or not codex_bin.startswith("/") or any(c.isspace() for c in codex_bin):
        raise Trial1b0Error("INVALID_CODEX_BIN", f"codex_bin must be a clean absolute path: {codex_bin!r}")
    if not isinstance(schema_path, str) or not schema_path.startswith("/") or any(c.isspace() for c in schema_path):
        raise Trial1b0Error("INVALID_SCHEMA_PATH", f"schema_path must be a clean absolute path: {schema_path!r}")
    if not isinstance(output_path, str) or not output_path.startswith("/") or any(c.isspace() for c in output_path):
        raise Trial1b0Error("INVALID_OUTPUT_PATH", f"output_path must be a clean absolute path: {output_path!r}")
    argv: list[str] = [
        codex_bin,
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--output-schema",
        schema_path,
        "--output-last-message",
        output_path,
    ]
    if model_id is not None:
        if not isinstance(model_id, str) or not SAFE_MODEL_ID_RE.fullmatch(model_id) or "latest" in model_id.lower():
            raise Trial1b0Error("INVALID_MODEL_ID", f"model_id must be fixed and safe: {model_id!r}")
        argv.extend(["--model", model_id])
    argv.append("-")
    return tuple(argv)


_FORBIDDEN_CLI_FLAGS = frozenset(
    {
        "--dangerously-bypass-approvals-and-sandbox",
        "--full-auto",
        "--yolo",
        "--add-dir",
        "-a",
        "--ask-for-approval",
        "--search",
        "--enable-web-search",
        "--cd",
        "-C",
    }
)


def validate_codex_exec_argv(
    argv: Sequence[str],
    *,
    expected_codex_bin: str = "/bin/codex",
    expected_schema_path: str = "/schema/result.json",
    expected_output_path: str = "/out/result.json",
    real_account_labels: Sequence[str] = (),
) -> None:
    """Verify argv strictly matches the pinned read-only stdin-only contract."""
    if not isinstance(argv, (list, tuple)) or len(argv) not in {11, 13}:
        raise Trial1b0Error("INVALID_CLI_ARGV", "CLI argv must match exact pinned flag sequence (11 or 13 tokens)")
    if any(not isinstance(item, str) or not item for item in argv):
        raise Trial1b0Error("INVALID_CLI_ARGV", "CLI argv items must be non-empty strings")
    for token in argv:
        flag = token.split("=", 1)[0]
        if flag in _FORBIDDEN_CLI_FLAGS:
            raise Trial1b0Error("FORBIDDEN_CLI_FLAG", f"Forbidden CLI flag in argv: {flag}")
    expected_prefix = [
        expected_codex_bin,
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--output-schema",
        expected_schema_path,
        "--output-last-message",
        expected_output_path,
    ]
    if list(argv[:10]) != expected_prefix:
        raise Trial1b0Error("INVALID_CLI_ARGV", "CLI argv prefix does not match pinned read-only command template")
    if argv[-1] != "-":
        raise Trial1b0Error("INVALID_CLI_ARGV", "CLI must read task input from stdin via trailing '-'")
    if len(argv) == 13:
        if argv[10] != "--model":
            raise Trial1b0Error("INVALID_CLI_ARGV", "Only optional '--model <pinned_id>' is permitted before '-'")
        model_id = argv[11]
        if not SAFE_MODEL_ID_RE.fullmatch(model_id) or "latest" in model_id.lower():
            raise Trial1b0Error("INVALID_MODEL_ID", f"model_id must be fixed and safe: {model_id!r}")
        validate_egress_payload(
            {"model": model_id},
            context="cli_metadata",
            forbidden_literals=real_account_labels,
        )


def render_om_analysis_slice_unit(limits: SliceResourceLimits) -> str:
    """Render standalone omanalysis.slice unit per v2 §4.3."""
    limits.validate()
    return (
        "[Unit]\n"
        "Description=Options Monitor isolated analysis sandbox slice\n"
        "\n"
        "[Slice]\n"
        "MemoryAccounting=yes\n"
        "CPUAccounting=yes\n"
        "TasksAccounting=yes\n"
        f"MemoryHigh={limits.memory_high}\n"
        f"MemoryMax={limits.memory_max}\n"
        "MemorySwapMax=0\n"
        f"CPUQuota={limits.cpu_quota}\n"
        f"TasksMax={limits.tasks_max}\n"
    )


def render_om_analysis_service_unit(
    *,
    transport_mode: TransportMode,
    limits: SandboxResourceLimits,
    loopback_port: int | None = None,
) -> str:
    """Render a complete, mutually exclusive om-analysis@.service unit for Mode A or Mode B.

    Per v2 §4.3:
    - Mode A (UDS direct): RestrictAddressFamilies=AF_UNIX, IPAddressDeny=any, no IPAddressAllow, no loopback port.
    - Mode B (private loopback HTTP -> UDS): RestrictAddressFamilies=AF_UNIX AF_INET,
      IPAddressDeny=any, IPAddressAllow=localhost, fixed loopback port passed to /bin/analysis-adapter.
    - Both modes are generated as complete standalone configurations; inheriting or mixing rules is forbidden.
    """
    limits.validate()
    if transport_mode not in ALLOWED_TRANSPORT_MODES:
        raise Trial1b0Error("INVALID_TRANSPORT_MODE", f"Unsupported transport_mode: {transport_mode!r}")

    if transport_mode == "mode_a_uds":
        if loopback_port is not None:
            raise Trial1b0Error("MODE_A_FORBIDS_LOOPBACK_PORT", "Mode A cannot specify loopback_port")
        network_lines = [
            "RestrictAddressFamilies=AF_UNIX",
            "IPAddressDeny=any",
        ]
        exec_start = (
            "/bin/analysis-adapter --mode uds --input /input/request.json "
            "--output /out/result.json --socket /model.sock"
        )
    else:
        if (
            not isinstance(loopback_port, int)
            or isinstance(loopback_port, bool)
            or not (1024 <= loopback_port <= 65535)
        ):
            raise Trial1b0Error("INVALID_LOOPBACK_PORT", "Mode B requires loopback_port in 1024..65535")
        network_lines = [
            "RestrictAddressFamilies=AF_UNIX AF_INET",
            "IPAddressDeny=any",
            "IPAddressAllow=localhost",
        ]
        exec_start = (
            f"/bin/analysis-adapter --mode loopback-uds --loopback-port {loopback_port} "
            "--input /input/request.json --output /out/result.json --socket /model.sock"
        )

    lines = [
        "[Unit]",
        f"Description=Options Monitor isolated analysis sandbox (%i, {transport_mode})",
        "PartOf=omanalysis.slice",
        "",
        "[Service]",
        "Type=exec",
        "Slice=omanalysis.slice",
        "User=om-analysis-worker",
        "Group=om-analysis-worker",
        "RootDirectory=/var/lib/om-analysis/immutable-root",
        "WorkingDirectory=/out",
        "MountAPIVFS=yes",
        "PrivateDevices=yes",
        "PrivateNetwork=yes",
        "PrivateIPC=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "ProtectProc=invisible",
        "ProcSubset=pid",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "AmbientCapabilities=",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectControlGroups=yes",
        "RestrictNamespaces=yes",
        "RestrictSUIDSGID=yes",
        *network_lines,
        "BindReadOnlyPaths=/var/lib/om-analysis/jobs/%i/input:/input",
        "BindReadOnlyPaths=/run/om-analysis-proxy/%i/model.sock:/model.sock",
        "BindPaths=/var/lib/om-analysis/jobs/%i/output:/out",
        "ReadWritePaths=/out",
        "Environment=HOME=/out/home TMPDIR=/out/tmp",
        f"ExecStart={exec_start}",
        "StandardInput=null",
        "StandardOutput=null",
        "StandardError=null",
        "LimitCORE=0",
        f"LimitFSIZE={limits.file_max}",
        f"MemoryHigh={limits.memory_high}",
        f"MemoryMax={limits.memory_max}",
        "MemorySwapMax=0",
        f"CPUQuota={limits.cpu_quota}",
        f"TasksMax={limits.tasks_max}",
        f"RuntimeMaxSec={limits.runtime_max_sec}s",
        f"TimeoutStopSec={limits.timeout_stop_sec}s",
        "KillMode=control-group",
        "KillSignal=SIGTERM",
        "SendSIGKILL=yes",
        "FinalKillSignal=SIGKILL",
        "Restart=no",
        "",
    ]
    unit_text = "\n".join(lines)
    validate_rendered_service_unit(unit_text, expected_mode=transport_mode)
    return unit_text


def _parse_systemd_section(unit_text: str, section_name: str) -> dict[str, list[str]]:
    if not isinstance(unit_text, str) or not unit_text.strip():
        raise Trial1b0Error("EMPTY_UNIT_TEXT", "Systemd unit text is empty")
    if UNRESOLVED_PLACEHOLDER_RE.search(unit_text):
        raise Trial1b0Error(
            "UNRESOLVED_TEMPLATE_PLACEHOLDER",
            "Systemd unit still contains unresolved @...@ placeholder(s)",
        )
    current: str | None = None
    entries: dict[str, list[str]] = {}
    for raw_line in unit_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            continue
        if current == section_name:
            if "=" not in line:
                raise Trial1b0Error("MALFORMED_UNIT_LINE", f"Malformed systemd directive: {line!r}")
            key, val = line.split("=", 1)
            entries.setdefault(key.strip(), []).append(val.strip())
    if not entries:
        raise Trial1b0Error("MISSING_UNIT_SECTION", f"Missing or empty [{section_name}] section")
    return entries


_REQUIRED_COMMON_SERVICE_EXACT: dict[str, str] = {
    "Type": "exec",
    "Slice": "omanalysis.slice",
    "User": "om-analysis-worker",
    "Group": "om-analysis-worker",
    "RootDirectory": "/var/lib/om-analysis/immutable-root",
    "WorkingDirectory": "/out",
    "MountAPIVFS": "yes",
    "PrivateDevices": "yes",
    "PrivateNetwork": "yes",
    "PrivateIPC": "yes",
    "ProtectSystem": "strict",
    "ProtectHome": "yes",
    "ProtectProc": "invisible",
    "ProcSubset": "pid",
    "NoNewPrivileges": "yes",
    "CapabilityBoundingSet": "",
    "AmbientCapabilities": "",
    "ProtectKernelTunables": "yes",
    "ProtectKernelModules": "yes",
    "ProtectControlGroups": "yes",
    "RestrictNamespaces": "yes",
    "RestrictSUIDSGID": "yes",
    "IPAddressDeny": "any",
    "ReadWritePaths": "/out",
    "Environment": "HOME=/out/home TMPDIR=/out/tmp",
    "StandardInput": "null",
    "StandardOutput": "null",
    "StandardError": "null",
    "LimitCORE": "0",
    "MemorySwapMax": "0",
    "RuntimeMaxSec": "175s",
    "TimeoutStopSec": "5s",
    "KillMode": "control-group",
    "KillSignal": "SIGTERM",
    "SendSIGKILL": "yes",
    "FinalKillSignal": "SIGKILL",
    "Restart": "no",
}

_FORBIDDEN_SERVICE_KEYS = frozenset(
    {
        "EnvironmentFile",
        "LoadCredential",
        "LoadCredentialEncrypted",
        "PassEnvironment",
        "SupplementaryGroups",
        "RootImage",
    }
)


def validate_rendered_service_unit(unit_text: str, *, expected_mode: TransportMode) -> dict[str, list[str]]:
    """Fail-closed static validation of om-analysis@.service enforcing v2 §4.3."""
    if expected_mode not in ALLOWED_TRANSPORT_MODES:
        raise Trial1b0Error("INVALID_TRANSPORT_MODE", f"Unsupported expected_mode: {expected_mode!r}")

    svc = _parse_systemd_section(unit_text, "Service")

    for forbidden in _FORBIDDEN_SERVICE_KEYS:
        if forbidden in svc:
            raise Trial1b0Error("FORBIDDEN_UNIT_DIRECTIVE", f"Worker unit must not declare {forbidden}")

    for key, expected_val in _REQUIRED_COMMON_SERVICE_EXACT.items():
        vals = svc.get(key)
        if vals != [expected_val]:
            raise Trial1b0Error(
                "UNIT_HARDENING_MISMATCH",
                f"Expected {key}={expected_val!r}, got {vals!r}",
            )

    # Verify exact bind mounts
    ro_binds = svc.get("BindReadOnlyPaths", [])
    expected_ro = [
        "/var/lib/om-analysis/jobs/%i/input:/input",
        "/run/om-analysis-proxy/%i/model.sock:/model.sock",
    ]
    if ro_binds != expected_ro:
        raise Trial1b0Error("UNIT_BIND_MISMATCH", f"BindReadOnlyPaths mismatch: {ro_binds!r}")

    rw_binds = svc.get("BindPaths", [])
    if rw_binds != ["/var/lib/om-analysis/jobs/%i/output:/out"]:
        raise Trial1b0Error("UNIT_BIND_MISMATCH", f"BindPaths mismatch: {rw_binds!r}")

    # Verify resource bounds
    for req_key in ("LimitFSIZE", "MemoryHigh", "MemoryMax", "CPUQuota", "TasksMax"):
        if len(svc.get(req_key, [])) != 1:
            raise Trial1b0Error("MISSING_RESOURCE_LIMIT", f"Expected single {req_key} directive")
    mem_high = parse_systemd_bytes(svc["MemoryHigh"][0])
    mem_max = parse_systemd_bytes(svc["MemoryMax"][0])
    if mem_high >= mem_max:
        raise Trial1b0Error("INVALID_RESOURCE_LIMIT", "MemoryHigh must be strictly less than MemoryMax")
    parse_systemd_bytes(svc["LimitFSIZE"][0])
    parse_cpu_quota_pct(svc["CPUQuota"][0])
    try:
        tasks_max = int(svc["TasksMax"][0])
    except ValueError as exc:
        raise Trial1b0Error("INVALID_RESOURCE_LIMIT", "TasksMax must be an integer") from exc
    if tasks_max < 4:
        raise Trial1b0Error("INVALID_RESOURCE_LIMIT", "TasksMax must be >= 4")

    # Verify ExecStart and strict Mode A / Mode B mutual exclusion
    exec_vals = svc.get("ExecStart", [])
    if len(exec_vals) != 1 or not exec_vals[0].startswith("/bin/analysis-adapter "):
        raise Trial1b0Error("INVALID_EXEC_START", f"ExecStart must invoke /bin/analysis-adapter: {exec_vals!r}")
    exec_cmd = exec_vals[0]

    af_vals = svc.get("RestrictAddressFamilies", [])
    ip_allow = svc.get("IPAddressAllow", [])
    if expected_mode == "mode_a_uds":
        if af_vals != ["AF_UNIX"]:
            raise Trial1b0Error("MODE_A_NETWORK_VIOLATION", f"Mode A requires AF_UNIX only, got {af_vals!r}")
        if ip_allow:
            raise Trial1b0Error("MODE_A_NETWORK_VIOLATION", f"Mode A forbids IPAddressAllow, got {ip_allow!r}")
        if "--mode uds " not in exec_cmd or "--loopback-port" in exec_cmd:
            raise Trial1b0Error("MODE_A_EXEC_VIOLATION", "Mode A ExecStart must use '--mode uds' without loopback port")
    else:
        if af_vals != ["AF_UNIX AF_INET"]:
            raise Trial1b0Error(
                "MODE_B_NETWORK_VIOLATION",
                f"Mode B requires exactly 'AF_UNIX AF_INET' (no AF_INET6), got {af_vals!r}",
            )
        if ip_allow != ["localhost"]:
            raise Trial1b0Error(
                "MODE_B_NETWORK_VIOLATION",
                f"Mode B requires exactly IPAddressAllow=localhost, got {ip_allow!r}",
            )
        if "--mode loopback-uds " not in exec_cmd or "--loopback-port " not in exec_cmd:
            raise Trial1b0Error(
                "MODE_B_EXEC_VIOLATION",
                "Mode B ExecStart must use '--mode loopback-uds --loopback-port <port>'",
            )
    return svc


def validate_rendered_slice_unit(
    slice_text: str,
    *,
    worker_limits: SandboxResourceLimits | None = None,
) -> dict[str, list[str]]:
    """Fail-closed static validation of omanalysis.slice."""
    sl = _parse_systemd_section(slice_text, "Slice")
    for key in ("MemoryAccounting", "CPUAccounting", "TasksAccounting"):
        if sl.get(key) != ["yes"]:
            raise Trial1b0Error("SLICE_ACCOUNTING_MISSING", f"Slice requires {key}=yes")
    if sl.get("MemorySwapMax") != ["0"]:
        raise Trial1b0Error("SLICE_SWAP_ENABLED", "Slice requires MemorySwapMax=0")
    for req_key in ("MemoryHigh", "MemoryMax", "CPUQuota", "TasksMax"):
        if len(sl.get(req_key, [])) != 1:
            raise Trial1b0Error("MISSING_SLICE_LIMIT", f"Slice requires single {req_key}")
    limits = SliceResourceLimits(
        memory_high=sl["MemoryHigh"][0],
        memory_max=sl["MemoryMax"][0],
        cpu_quota=sl["CPUQuota"][0],
        tasks_max=int(sl["TasksMax"][0]),
    )
    limits.validate(worker=worker_limits)
    return sl


# Canonical JSON Schema for --output-schema /schema/result.json (Design v2 §6.2).
ANALYSIS_RESULT_V1_SCHEMA: dict[str, Any] = {
    "title": ANALYSIS_RESULT_SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "run_id",
        "kind",
        "scope",
        "snapshot_sha256",
        "summary",
        "evidence_refs",
        "findings",
        "risks",
        "limitations",
    ],
    "properties": {
        "schema_version": {"const": ANALYSIS_RESULT_SCHEMA_VERSION},
        "run_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
        "kind": {"type": "string", "enum": ["weekly", "instant"]},
        "scope": {
            "type": "object",
            "additionalProperties": False,
            "required": ["account_alias", "market", "as_of", "schema_version"],
            "properties": {
                "account_alias": {"type": "string", "enum": ["account_a", "account_b"]},
                "market": {"type": "string", "enum": ["HK", "US"]},
                "as_of": {"type": "string", "minLength": 20, "maxLength": 40},
                "schema_version": {"const": SNAPSHOT_SCHEMA_VERSION},
            },
        },
        "snapshot_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "summary": {"type": "string", "minLength": 1, "maxLength": 600},
        "evidence_refs": {
            "type": "array",
            "minItems": 0,
            "maxItems": 12,
            "items": {"$ref": "#/$defs/evidence"},
        },
        "findings": {
            "type": "array",
            "minItems": 0,
            "maxItems": 12,
            "items": {"$ref": "#/$defs/finding"},
        },
        "risks": {
            "type": "array",
            "minItems": 0,
            "maxItems": 12,
            "items": {"$ref": "#/$defs/note"},
        },
        "limitations": {
            "type": "array",
            "minItems": 0,
            "maxItems": 12,
            "items": {"$ref": "#/$defs/note"},
        },
    },
    "$defs": {
        "evidence": {
            "type": "object",
            "additionalProperties": False,
            "required": ["fact_id", "value", "unit"],
            "properties": {
                "fact_id": {"type": "string", "minLength": 1, "maxLength": 128},
                "value": {"type": "number"},
                "unit": {"type": "string", "minLength": 1, "maxLength": 32},
            },
        },
        "finding": {
            "type": "object",
            "additionalProperties": False,
            "required": ["topic", "interpretation", "evidence_refs"],
            "properties": {
                "topic": {"type": "string", "minLength": 1, "maxLength": 80},
                "interpretation": {"type": "string", "minLength": 1, "maxLength": 400},
                "evidence_refs": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10,
                    "items": {"$ref": "#/$defs/evidence"},
                },
            },
        },
        "note": {
            "type": "object",
            "additionalProperties": False,
            "required": ["text", "evidence_refs"],
            "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": 300},
                "evidence_refs": {
                    "type": "array",
                    "minItems": 0,
                    "maxItems": 10,
                    "items": {"$ref": "#/$defs/evidence"},
                },
            },
        },
    },
}


def _check_exact_keys(obj: Any, required: set[str], *, path: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", f"{path} must be an object")
    keys = set(obj.keys())
    extra = sorted(keys - required)
    missing = sorted(required - keys)
    if extra:
        raise Trial1b0Error("RESULT_SCHEMA_EXTRA_KEYS", f"{path} has extra keys: {extra}")
    if missing:
        raise Trial1b0Error("RESULT_SCHEMA_MISSING_KEYS", f"{path} is missing keys: {missing}")
    return obj


def _check_bounded_text(value: Any, *, min_len: int, max_len: int, path: str) -> str:
    if not isinstance(value, str):
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", f"{path} must be a string")
    stripped = value.strip()
    if len(stripped) < min_len or len(value) > max_len:
        raise Trial1b0Error(
            "RESULT_SCHEMA_LENGTH_INVALID",
            f"{path} length must be within {min_len}..{max_len}",
        )
    return value


def _check_evidence_item(item: Any, *, path: str) -> None:
    obj = _check_exact_keys(item, {"fact_id", "value", "unit"}, path=path)
    fact_id = obj["fact_id"]
    if not isinstance(fact_id, str) or not FACT_ID_RE.fullmatch(fact_id):
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", f"{path}.fact_id is invalid")
    val = obj["value"]
    if isinstance(val, bool) or not isinstance(val, (int, float, Decimal)):
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", f"{path}.value must be a finite number")
    if isinstance(val, float) and not math.isfinite(val):
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", f"{path}.value must be finite")
    try:
        dec = Decimal(str(val))
    except InvalidOperation as exc:
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", f"{path}.value is not a valid decimal") from exc
    if not dec.is_finite():
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", f"{path}.value must be finite")
    unit = obj["unit"]
    if not isinstance(unit, str) or not UNIT_RE.fullmatch(unit):
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", f"{path}.unit is invalid")


def validate_result_v1_payload(
    payload: Any,
    *,
    expected_run_id: str | None = None,
    expected_kind: str | None = None,
    expected_scope: Mapping[str, Any] | None = None,
    expected_snapshot_sha256: str | None = None,
    real_account_labels: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate a single om.analysis.result.v1 JSON object for Stage 1b-0 fixture trials."""
    root = _check_exact_keys(
        payload,
        {
            "schema_version",
            "run_id",
            "kind",
            "scope",
            "snapshot_sha256",
            "summary",
            "evidence_refs",
            "findings",
            "risks",
            "limitations",
        },
        path="result",
    )
    if root["schema_version"] != ANALYSIS_RESULT_SCHEMA_VERSION:
        raise Trial1b0Error("RESULT_SCHEMA_VERSION_MISMATCH", "schema_version must be om.analysis.result.v1")
    run_id = validate_trial_run_id(root["run_id"])
    if expected_run_id is not None and run_id != expected_run_id:
        raise Trial1b0Error("RESULT_RUN_ID_MISMATCH", f"run_id mismatch: {run_id!r} != {expected_run_id!r}")

    kind = root["kind"]
    if kind not in ALLOWED_RESULT_KINDS:
        raise Trial1b0Error("RESULT_KIND_INVALID", f"Invalid kind: {kind!r}")
    if expected_kind is not None and kind != expected_kind:
        raise Trial1b0Error("RESULT_KIND_MISMATCH", f"kind mismatch: {kind!r} != {expected_kind!r}")

    scope = _check_exact_keys(
        root["scope"],
        {"account_alias", "market", "as_of", "schema_version"},
        path="result.scope",
    )
    if scope["account_alias"] not in ALLOWED_ACCOUNT_ALIASES:
        raise Trial1b0Error("RESULT_SCOPE_INVALID", "Invalid scope.account_alias")
    if scope["market"] not in ALLOWED_MARKETS:
        raise Trial1b0Error("RESULT_SCOPE_INVALID", "Invalid scope.market")
    if scope["schema_version"] != SNAPSHOT_SCHEMA_VERSION:
        raise Trial1b0Error("RESULT_SCOPE_INVALID", "Invalid scope.schema_version")
    try:
        normalized_as_of = format_utc_iso(parse_utc_timestamp(scope["as_of"], field_name="result.scope.as_of"))
    except Exception as exc:
        raise Trial1b0Error("RESULT_SCOPE_INVALID", f"Invalid scope.as_of: {exc}") from exc
    if scope["as_of"] != normalized_as_of:
        raise Trial1b0Error("RESULT_SCOPE_INVALID", "scope.as_of must be normalized UTC ISO-8601")

    if expected_scope is not None:
        if dict(scope) != dict(expected_scope):
            raise Trial1b0Error("RESULT_SCOPE_MISMATCH", "result.scope does not match expected task scope")

    snap_sha = root["snapshot_sha256"]
    if not is_sha256_hex(snap_sha):
        raise Trial1b0Error("RESULT_SNAPSHOT_SHA_INVALID", "snapshot_sha256 must be 64 lowercase hex chars")
    if expected_snapshot_sha256 is not None and snap_sha != expected_snapshot_sha256:
        raise Trial1b0Error("RESULT_SNAPSHOT_SHA_MISMATCH", "snapshot_sha256 does not match task snapshot")

    _check_bounded_text(root["summary"], min_len=1, max_len=600, path="result.summary")

    ev_refs = root["evidence_refs"]
    if not isinstance(ev_refs, list) or len(ev_refs) > 12:
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", "result.evidence_refs must be a list of 0..12 items")
    for idx, item in enumerate(ev_refs):
        _check_evidence_item(item, path=f"result.evidence_refs[{idx}]")

    findings = root["findings"]
    if not isinstance(findings, list) or len(findings) > 12:
        raise Trial1b0Error("RESULT_SCHEMA_INVALID", "result.findings must be a list of 0..12 items")
    for idx, f_item in enumerate(findings):
        f_obj = _check_exact_keys(f_item, {"topic", "interpretation", "evidence_refs"}, path=f"result.findings[{idx}]")
        _check_bounded_text(f_obj["topic"], min_len=1, max_len=80, path=f"result.findings[{idx}].topic")
        _check_bounded_text(
            f_obj["interpretation"],
            min_len=1,
            max_len=400,
            path=f"result.findings[{idx}].interpretation",
        )
        f_refs = f_obj["evidence_refs"]
        if not isinstance(f_refs, list) or not (1 <= len(f_refs) <= 10):
            raise Trial1b0Error(
                "RESULT_SCHEMA_INVALID",
                f"result.findings[{idx}].evidence_refs must have 1..10 items",
            )
        for r_idx, r_item in enumerate(f_refs):
            _check_evidence_item(r_item, path=f"result.findings[{idx}].evidence_refs[{r_idx}]")

    for section_name in ("risks", "limitations"):
        notes = root[section_name]
        if not isinstance(notes, list) or len(notes) > 12:
            raise Trial1b0Error("RESULT_SCHEMA_INVALID", f"result.{section_name} must be a list of 0..12 items")
        for idx, n_item in enumerate(notes):
            n_obj = _check_exact_keys(n_item, {"text", "evidence_refs"}, path=f"result.{section_name}[{idx}]")
            _check_bounded_text(n_obj["text"], min_len=1, max_len=300, path=f"result.{section_name}[{idx}].text")
            n_refs = n_obj["evidence_refs"]
            if not isinstance(n_refs, list) or len(n_refs) > 10:
                raise Trial1b0Error(
                    "RESULT_SCHEMA_INVALID",
                    f"result.{section_name}[{idx}].evidence_refs must have 0..10 items",
                )
            for r_idx, r_item in enumerate(n_refs):
                _check_evidence_item(r_item, path=f"result.{section_name}[{idx}].evidence_refs[{r_idx}]")

    # v2 §6.2 item 3: empty findings MUST include at least one limitation explaining why.
    if len(findings) == 0 and len(root["limitations"]) == 0:
        raise Trial1b0Error(
            "EMPTY_FINDINGS_REQUIRES_LIMITATION",
            "When findings is empty, limitations must include at least one explanation entry",
        )

    # Filter model output through Stage 1a fail-closed egress/safety guard (v2 §3.3 & §6.2).
    validate_egress_payload(
        dict(root),
        context="response",
        forbidden_literals=real_account_labels,
    )
    return dict(root)


def parse_and_validate_result_v1_bytes(
    raw_bytes: bytes,
    *,
    max_bytes: int = 65536,
    expected_run_id: str | None = None,
    expected_kind: str | None = None,
    expected_scope: Mapping[str, Any] | None = None,
    expected_snapshot_sha256: str | None = None,
    real_account_labels: Sequence[str] = (),
) -> dict[str, Any]:
    """Parse strict UTF-8 JSON bytes (1..65536 bytes, no dup keys/NaN) and validate result.v1."""
    if not isinstance(raw_bytes, (bytes, bytearray)) or not (1 <= len(raw_bytes) <= max_bytes):
        raise Trial1b0Error(
            "RESULT_BYTES_OUT_OF_RANGE",
            f"Result file must be 1..{max_bytes} bytes, got {len(raw_bytes) if isinstance(raw_bytes, (bytes, bytearray)) else 'non-bytes'}",
        )
    try:
        parsed = load_strict_json_bytes(bytes(raw_bytes), label="result.json")
    except Exception as exc:
        raise Trial1b0Error("RESULT_JSON_INVALID", f"Strict JSON parsing failed: {exc}") from exc
    return validate_result_v1_payload(
        parsed,
        expected_run_id=expected_run_id,
        expected_kind=expected_kind,
        expected_scope=expected_scope,
        expected_snapshot_sha256=expected_snapshot_sha256,
        real_account_labels=real_account_labels,
    )
