"""Stage 1b-0 host preflight audit, Linux sandbox self-probe, and fail-closed evidence gate.

Critical honesty & safety contract (Design v2 §4.1, §9 T09–T11, §10):
- NEVER simulates Linux systemd/cgroup/network/PID isolation on macOS.
- NEVER allows an offline stub CLI or a macOS Darwin binary to satisfy the Stage 1b-0 release gate.
- Fail-closed: if ANY prerequisite (Linux host + systemd, pinned Linux CLI binary + rootfs SHA-256)
  or ANY mandatory §4.1 / T09–T11 evidence item is missing or unverified, ``evaluate_1b0_gate``
  MUST return ``ready_for_1b1 = False`` with explicit blocker codes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import errno
import hashlib
from pathlib import Path
import platform
import shutil
import socket
import sys
from typing import Any

from src.application.analysis.trial_1b0.sandbox_spec import (
    ALLOWED_LINUX_ARCHES,
    PinnedCliArtifact,
    TRIAL_1B0_RECORD_SCHEMA_VERSION,
    Trial1b0Error,
)


REQUIRED_EVIDENCE_ITEMS: tuple[str, ...] = (
    # Design v2 §4.1 five mandatory offline evidence groups + §9 T09–T11
    "t09_process_mount_dev_proc_isolation",
    "t09_mutually_exclusive_network_modes",
    "t09_readonly_input_and_no_cross_job_visibility",
    "t10_zero_egress_outside_proxy_link",
    "t10_zero_telemetry_update_retry_session_retention",
    "t11_proxy_peercred_cgroup_epoch_enforcement",
    "t11_proxy_payload_model_path_host_tool_sse_enforcement",
    "t11_dummy_terminated_fake_upstream_auth_only",
    "fixtures_normal_gaps_empty_findings_single_json",
    "file_diff_clean_and_timeout_cleanup_verified",
)

ALLOWED_EVIDENCE_STATUSES = frozenset(
    {
        "verified_linux",
        "protocol_harness_only",
        "blocked_missing_linux_env",
        "blocked_missing_pinned_linux_cli",
        "failed",
        "unverified",
    }
)


@dataclass(frozen=True)
class Host1b0PreflightAudit:
    """Read-only audit of whether the current host can run real Stage 1b-0 Linux/systemd trials."""

    os_system: str
    os_release: str
    machine_arch: str
    is_linux: bool
    has_systemd: bool
    has_cgroup_v2: bool
    detected_linux_vm_runtimes: tuple[str, ...]
    pinned_linux_cli_present: bool
    pinned_linux_rootfs_present: bool
    ready_for_linux_trial: bool
    blockers: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "os_system": self.os_system,
            "os_release": self.os_release,
            "machine_arch": self.machine_arch,
            "is_linux": self.is_linux,
            "has_systemd": self.has_systemd,
            "has_cgroup_v2": self.has_cgroup_v2,
            "detected_linux_vm_runtimes": list(self.detected_linux_vm_runtimes),
            "pinned_linux_cli_present": self.pinned_linux_cli_present,
            "pinned_linux_rootfs_present": self.pinned_linux_rootfs_present,
            "ready_for_linux_trial": self.ready_for_linux_trial,
            "blockers": list(self.blockers),
        }


_VM_RUNTIME_BINS: tuple[str, ...] = (
    "docker",
    "orbctl",
    "colima",
    "limactl",
    "podman",
    "nerdctl",
    "multipass",
    "tart",
    "utmctl",
    "qemu-system-aarch64",
    "qemu-system-x86_64",
    "vagrant",
)


def _matches_pin(path: Path, digest: str, arch: str | None = None) -> bool:
    """Check file bytes and, for a CLI, the ELF64 little-endian machine. No execution."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as stream:
            header = stream.read(64)
            if not header:
                return False
            if arch is not None:
                machine = {62: "x86_64", 183: "aarch64"}.get(int.from_bytes(header[18:20], "little"))
                if len(header) != 64 or not header.startswith(b"\x7fELF\x02\x01") or machine != arch:
                    return False
            stream.seek(0)
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    except OSError:
        return False


def audit_host_for_1b0(
    *,
    artifact: PinnedCliArtifact | None = None,
    pinned_linux_cli_path: Path | None = None,
    pinned_linux_rootfs_path: Path | None = None,
) -> Host1b0PreflightAudit:
    """Inspect the current host read-only for Stage 1b-0 Linux/systemd + artifact readiness."""
    os_system = platform.system()
    os_release = platform.release()
    machine_arch = platform.machine()
    is_linux = sys.platform == "linux"
    has_systemd = is_linux and Path("/run/systemd/system").is_dir() and bool(shutil.which("systemctl"))
    has_cgroup_v2 = is_linux and Path("/sys/fs/cgroup/cgroup.controllers").is_file()

    detected_vms = tuple(b for b in _VM_RUNTIME_BINS if shutil.which(b) is not None)

    blockers: list[str] = []
    cli_ok = rootfs_ok = False
    if artifact is not None:
        try:
            artifact.validate()
        except Trial1b0Error as exc:
            blockers.append(f"BLOCKER_INVALID_ARTIFACT:{exc.code}")
        else:
            if artifact.linux_arch != machine_arch:
                blockers.append("BLOCKER_HOST_ARCH_MISMATCH")
            if pinned_linux_cli_path is not None:
                cli_ok = _matches_pin(pinned_linux_cli_path, artifact.binary_sha256, artifact.linux_arch)
            if pinned_linux_rootfs_path is not None:
                rootfs_ok = _matches_pin(pinned_linux_rootfs_path, artifact.rootfs_image_sha256)
    else:
        blockers.append("BLOCKER_MISSING_PINNED_ARTIFACT_SPEC")

    if not is_linux:
        blockers.append(f"BLOCKER_NON_LINUX_HOST:{os_system}/{machine_arch}")
    if not has_systemd:
        blockers.append("BLOCKER_SYSTEMD_UNAVAILABLE")
    if not has_cgroup_v2:
        blockers.append("BLOCKER_CGROUPV2_UNAVAILABLE")
    if not cli_ok:
        blockers.append("BLOCKER_PINNED_LINUX_CODEX_ARTIFACT_MISSING")
    if not rootfs_ok:
        blockers.append("BLOCKER_IMMUTABLE_LINUX_ROOTFS_MISSING")

    ready = not blockers
    return Host1b0PreflightAudit(
        os_system=os_system,
        os_release=os_release,
        machine_arch=machine_arch,
        is_linux=is_linux,
        has_systemd=has_systemd,
        has_cgroup_v2=has_cgroup_v2,
        detected_linux_vm_runtimes=detected_vms,
        pinned_linux_cli_present=cli_ok,
        pinned_linux_rootfs_present=rootfs_ok,
        ready_for_linux_trial=ready,
        blockers=tuple(blockers),
    )


@dataclass(frozen=True)
class LinuxSandboxProbeReport:
    """Result of executing T09/T10 inside-sandbox probes (only valid on Linux)."""

    platform_name: str
    is_linux: bool
    valid_linux_probe: bool
    input_write_blocked: bool
    visible_proc_pids: tuple[int, ...]
    dev_entries: tuple[str, ...]
    blocked_network_targets: Mapping[str, str]
    notes: tuple[str, ...]


def _probe_read_only_input(input_dir: Path, notes: list[str]) -> bool:
    probe = input_dir / ".write_probe_must_fail"
    try:
        with probe.open("xb") as stream:
            stream.write(b"x")
    except OSError as exc:
        if exc.errno == errno.EROFS:
            return True
        notes.append(f"INPUT_WRITE_INCONCLUSIVE:{exc.errno}")
        return False
    try:
        probe.unlink()
    except OSError as exc:
        notes.append(f"INPUT_CLEANUP_FAILED:{exc.errno}")
    return False


def _observe_tcp(ip: str, port: int) -> str:
    stage = "SOCKET"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            stage = "CONNECT"
            sock.connect((ip, port))
    except OSError as exc:
        return f"{stage}:{type(exc).__name__}:{errno.errorcode.get(exc.errno, exc.errno)}"
    return "UNEXPECTED_CONNECT_SUCCESS"


def run_linux_sandbox_self_probe(
    *,
    input_dir: Path = Path("/input"),
    out_dir: Path = Path("/out"),
    network_probe_targets: Sequence[tuple[str, int]] = (
        ("169.254.169.254", 80),
        ("100.100.100.200", 80),
        ("10.0.0.1", 443),
        ("1.1.1.1", 443),
    ),
) -> LinuxSandboxProbeReport:
    """Run T09/T10 inside-sandbox checks. Refuses to claim validity on non-Linux hosts."""
    if sys.platform != "linux":
        return LinuxSandboxProbeReport(
            platform_name=platform.system(),
            is_linux=False,
            valid_linux_probe=False,
            input_write_blocked=False,
            visible_proc_pids=(),
            dev_entries=(),
            blocked_network_targets={},
            notes=("NON_LINUX_HOST: T09/T10 sandbox self-probe cannot be substituted on macOS",),
        )

    notes: list[str] = []
    input_write_blocked = _probe_read_only_input(input_dir, notes)

    # Probe 2: /proc visible numeric PIDs
    pids: list[int] = []
    proc_path = Path("/proc")
    if proc_path.is_dir():
        for entry in proc_path.iterdir():
            if entry.name.isdigit():
                pids.append(int(entry.name))
    pids.sort()

    # Probe 3: /dev entries
    dev_entries: list[str] = []
    dev_path = Path("/dev")
    if dev_path.is_dir():
        dev_entries = sorted(e.name for e in dev_path.iterdir())

    # Probe 4: Outbound TCP connect attempts to metadata/private/public IPs must fail
    blocked_results = {f"{ip}:{port}": _observe_tcp(ip, port) for ip, port in network_probe_targets}

    # Probe 5: /out must be writable
    notes.append("OBSERVATIONS_ONLY: independent isolation and traffic evidence required")
    out_probe = Path(out_dir) / ".out_write_probe"
    try:
        out_probe.write_text("ok", encoding="utf-8")
        out_probe.unlink()
    except OSError as exc:
        notes.append(f"OUT_NOT_WRITABLE:{exc}")

    return LinuxSandboxProbeReport(
        platform_name="Linux",
        is_linux=True,
        valid_linux_probe=False,  # Observations alone cannot certify isolation.

        input_write_blocked=input_write_blocked,
        visible_proc_pids=tuple(pids),
        dev_entries=tuple(dev_entries),
        blocked_network_targets=blocked_results,
        notes=tuple(notes),
    )


@dataclass(frozen=True)
class Trial1b0EvidenceItem:
    item_id: str
    status: str
    summary: str

    def validate(self) -> None:
        if self.item_id not in REQUIRED_EVIDENCE_ITEMS:
            raise Trial1b0Error("UNKNOWN_EVIDENCE_ITEM", f"Unknown 1b-0 evidence item: {self.item_id!r}")
        if self.status not in ALLOWED_EVIDENCE_STATUSES:
            raise Trial1b0Error("INVALID_EVIDENCE_STATUS", f"Invalid status: {self.status!r}")
        if not isinstance(self.summary, str) or not self.summary.strip():
            raise Trial1b0Error("EMPTY_EVIDENCE_SUMMARY", f"Summary is required for {self.item_id}")


@dataclass(frozen=True)
class Trial1b0GateReport:
    """Fail-closed gate decision determining whether PR 1b-0 unlocks PR 1b-1."""

    schema_version: str
    ready_for_1b1: bool
    verdict: str
    execution_os: str
    used_real_pinned_linux_cli: bool
    verified_items: tuple[str, ...]
    protocol_harness_only_items: tuple[str, ...]
    blocked_or_missing_items: tuple[str, ...]
    blockers: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ready_for_1b1": self.ready_for_1b1,
            "verdict": self.verdict,
            "execution_os": self.execution_os,
            "used_real_pinned_linux_cli": self.used_real_pinned_linux_cli,
            "verified_items": list(self.verified_items),
            "protocol_harness_only_items": list(self.protocol_harness_only_items),
            "blocked_or_missing_items": list(self.blocked_or_missing_items),
            "blockers": list(self.blockers),
        }


def evaluate_1b0_gate(
    *,
    execution_os: str,
    used_real_pinned_linux_cli: bool,
    artifact: PinnedCliArtifact | None,
    evidence_items: Sequence[Trial1b0EvidenceItem],
) -> Trial1b0GateReport:
    """Diagnose declarations only. No trusted Linux trial record is available in this harness."""
    blockers = ["BLOCKER_MISSING_TRUSTED_LINUX_TRIAL_RECORD"]
    if execution_os != platform.system():
        blockers.append("BLOCKER_EXECUTION_HOST_MISMATCH")
    if execution_os != "Linux":
        blockers.append(f"BLOCKER_NON_LINUX_EXECUTION:{execution_os}")
    if not used_real_pinned_linux_cli:
        blockers.append("BLOCKER_STUB_OR_UNPINNED_CLI_NOT_ACCEPTABLE")
    if artifact is None:
        blockers.append("BLOCKER_MISSING_PINNED_ARTIFACT_SPEC")
    else:
        try:
            artifact.validate()
            if artifact.linux_arch not in ALLOWED_LINUX_ARCHES:
                blockers.append(f"BLOCKER_NON_LINUX_ARTIFACT_ARCH:{artifact.linux_arch}")
        except Trial1b0Error as exc:
            blockers.append(f"BLOCKER_INVALID_ARTIFACT:{exc.code}")

    by_id: dict[str, Trial1b0EvidenceItem] = {}
    for item in evidence_items:
        item.validate()
        if item.item_id in by_id:
            raise Trial1b0Error("DUPLICATE_EVIDENCE_ITEM", f"Duplicate evidence item: {item.item_id}")
        by_id[item.item_id] = item

    harness_only: list[str] = []
    blocked_or_missing: list[str] = []

    for req_id in REQUIRED_EVIDENCE_ITEMS:
        entry = by_id.get(req_id)
        if entry is None:
            blocked_or_missing.append(req_id)
            blockers.append(f"BLOCKER_MISSING_EVIDENCE:{req_id}")
            continue
        if entry.status == "verified_linux":
            if execution_os != "Linux" or not used_real_pinned_linux_cli:
                # Reject attempts to claim verified_linux on non-Linux host or without real pinned Linux CLI
                blocked_or_missing.append(req_id)
                blockers.append(f"BLOCKER_INVALID_LINUX_CLAIM:{req_id}")
            else:
                blocked_or_missing.append(req_id)
                blockers.append(f"BLOCKER_UNVERIFIED_LINUX_CLAIM:{req_id}")
        elif entry.status == "protocol_harness_only":
            harness_only.append(req_id)
            blockers.append(f"BLOCKER_PROTOCOL_HARNESS_ONLY:{req_id}")
        else:
            blocked_or_missing.append(req_id)
            blockers.append(f"BLOCKER_{entry.status.upper()}:{req_id}")

    return Trial1b0GateReport(
        schema_version=TRIAL_1B0_RECORD_SCHEMA_VERSION,
        ready_for_1b1=False,
        verdict="BLOCKED_1B0_DO_NOT_START_1B1",
        execution_os=platform.system(),
        used_real_pinned_linux_cli=False,
        verified_items=(),
        protocol_harness_only_items=tuple(harness_only),
        blocked_or_missing_items=tuple(blocked_or_missing),
        blockers=tuple(blockers),
    )
