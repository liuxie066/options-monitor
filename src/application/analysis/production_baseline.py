"""Phase 1b-1 verified 1b-0 production baseline, Codex 0.128.0 argv contract, and Mode B systemd template."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat
from typing import Any

from src.application.analysis.egress_guard import validate_egress_payload
from src.application.analysis.trial_1b0.sandbox_spec import (
    ALLOWED_LINUX_ARCHES,
    ANALYSIS_RESULT_SCHEMA_VERSION,
    ANALYSIS_RESULT_V1_SCHEMA,
    DUMMY_API_KEY_PLACEHOLDER,
    SAFE_MODEL_ID_RE,
    UNRESOLVED_PLACEHOLDER_RE,
    SandboxResourceLimits,
    SliceResourceLimits,
    Trial1b0Error,
    parse_cpu_quota_pct,
    parse_systemd_bytes,
    render_om_analysis_slice_unit,
    validate_rendered_slice_unit,
    validate_trial_run_id,
)


PRODUCTION_ENTRY_ENABLED_DEFAULT = False

PINNED_CODEX_CLI_NAME = "codex"
PINNED_CODEX_VERSION = "0.128.0"
PINNED_CODEX_ARCH = "x86_64"
PINNED_CODEX_LIBC = "musl"
PINNED_CODEX_BINARY_SHA256 = "ee37d1c34afdc84d4ede02e7593d968fb70e35f82780920a2fef861bf7c9f1d6"

PINNED_CODEX_BASELINE_FLAGS: tuple[str, ...] = (
    "--ephemeral",
    "--ignore-user-config",
    "-c",
    'history.persistence="none"',
    "-c",
    "skills.bundled.enabled=false",
)

PRODUCTION_SANDBOX_UID = 999
PRODUCTION_SANDBOX_GID = 988
PRODUCTION_RUNTIME_MAX_SEC = 175
PRODUCTION_TIMEOUT_STOP_SEC = 5
PRODUCTION_OUT_TMPFS_DEFAULT_SIZE = "16M"
PRODUCTION_DEFAULT_LOOPBACK_PORT = 18443
PRODUCTION_DEFAULT_ROOT_IMAGE = "/var/lib/om-analysis/worker.squashfs"
PRODUCTION_DEFAULT_ROOT_IMAGE_OPTIONS = "root:ro"
PRODUCTION_DEFAULT_JOBS_HOST_ROOT = "/var/lib/om-analysis/jobs"
PRODUCTION_MODE_B_UNIT_TEMPLATE_DEFAULT = "om-analysis-modeb@%i.service"
PRODUCTION_DEFAULT_ENTRYPOINT = "/entry.sh"
PRODUCTION_SANDBOX_PROXY_DIR = "/proxy"
PRODUCTION_SANDBOX_SOCKET_PATH = "/proxy/model.sock"

PRODUCTION_DENIED_SYSCALL_GROUPS: tuple[str, ...] = (
    "~@network-io",
    "@mount",
    "@reboot",
    "@swap",
    "@raw-io",
    "@debug",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
)
PRODUCTION_ALLOWED_NETWORK_SYSCALLS: tuple[str, ...] = (
    "socket",
    "socketpair",
    "bind",
    "listen",
    "accept",
    "accept4",
    "connect",
    "getsockname",
    "getpeername",
    "getsockopt",
    "setsockopt",
    "sendto",
    "recvfrom",
    "sendmsg",
    "recvmsg",
    "shutdown",
)
PRODUCTION_SYSCALL_DENY_SPEC = " ".join(PRODUCTION_DENIED_SYSCALL_GROUPS)
PRODUCTION_SYSCALL_ALLOW_SPEC = " ".join(PRODUCTION_ALLOWED_NETWORK_SYSCALLS)
PRODUCTION_MODE_B_ADDRESS_FAMILIES = "AF_UNIX AF_INET"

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
        "--profile",
        "-p",
    }
)

_FORBIDDEN_UNIT_DIRECTIVES = frozenset(
    {
        "EnvironmentFile",
        "LoadCredential",
        "LoadCredentialEncrypted",
        "PassEnvironment",
        "SupplementaryGroups",
        "ExecStartPre",
        "ExecStartPost",
        "ExecReload",
        "DynamicUser",
    }
)

_ALLOWED_HOST_ROOT_PREFIXES: tuple[str, ...] = (
    "/var/lib/om-analysis/",
    "/run/",
)

_FORBIDDEN_ENTRYPOINT_PREFIXES: tuple[str, ...] = (
    "/out",
    "/tmp",
    "/input",
    "/proxy",
    "/dev",
    "/proc",
    "/sys",
    "/run",
    "/var",
    "/home",
    "/root",
)


class ProductionAnalysisError(ValueError):
    """Fail-closed domain error raised for Phase 1b-1 baseline, proxy, shim, or adapter violations."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})


def _validate_clean_abs_path(value: str, *, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or len(value) > 256
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
        or ".." in value.split("/")
    ):
        raise ProductionAnalysisError("INVALID_PATH", f"{label} must be a clean absolute path without traversal")
    return value.rstrip("/") or "/"


def _validate_restricted_entrypoint_path(value: str, *, label: str = "adapter_bin") -> str:
    clean = _validate_clean_abs_path(value, label=label)
    if clean == "/":
        raise ProductionAnalysisError("INVALID_ENTRYPOINT_PATH", f"{label} must point to a file inside the read-only root")
    if not all(
        ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "._/-"
        for ch in clean
    ):
        raise ProductionAnalysisError("INVALID_ENTRYPOINT_PATH", f"{label} contains disallowed path characters")
    for prefix in _FORBIDDEN_ENTRYPOINT_PREFIXES:
        if clean == prefix or clean.startswith(f"{prefix}/"):
            raise ProductionAnalysisError(
                "INVALID_ENTRYPOINT_PATH",
                f"{label} must reside inside the immutable root image, not under {prefix}",
            )
    return clean


def validate_mode_b_unit_template(template_name: str) -> str:
    """Validate a Mode B systemd template unit name (default: om-analysis-modeb@%i.service)."""
    if not isinstance(template_name, str) or not template_name.endswith("@%i.service"):
        raise ProductionAnalysisError(
            "INVALID_UNIT_TEMPLATE",
            f"Mode B unit template must end with '@%i.service': {template_name!r}",
        )
    prefix = template_name[: -len("@%i.service")]
    if (
        not (len("om-analysis") <= len(prefix) <= 64)
        or not prefix.startswith("om-analysis")
        or not all(("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in "-_" for ch in prefix)
    ):
        raise ProductionAnalysisError(
            "INVALID_UNIT_TEMPLATE",
            f"Mode B unit template prefix must start with 'om-analysis' and use [a-z0-9_-]: {template_name!r}",
        )
    return template_name


def format_mode_b_unit_name(template_name: str, run_id: str) -> str:
    """Instantiate a validated Mode B systemd unit name for a single run_id."""
    clean_tpl = validate_mode_b_unit_template(template_name)
    try:
        validate_trial_run_id(run_id)
    except Trial1b0Error as exc:
        raise ProductionAnalysisError(exc.code, exc.message) from exc
    return clean_tpl.replace("%i", run_id, 1)


def verify_pinned_codex_binary_file(
    path: Path,
    *,
    expected_sha256: str = PINNED_CODEX_BINARY_SHA256,
    expected_arch: str = PINNED_CODEX_ARCH,
) -> str:
    """Verify a local Linux ELF64 runner binary matches the pinned 1b-0 SHA-256 without executing it."""
    if expected_arch not in ALLOWED_LINUX_ARCHES:
        raise ProductionAnalysisError("INVALID_LINUX_ARCH", f"Unsupported Linux arch: {expected_arch!r}")
    if path.is_symlink():
        raise ProductionAnalysisError("SYMLINK_REJECTED", "Pinned Codex binary path must not be a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise ProductionAnalysisError("RUNNER_BINARY_UNREADABLE", f"Cannot open runner binary: {type(exc).__name__}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ProductionAnalysisError("RUNNER_BINARY_NOT_REGULAR", "Pinned Codex binary must be a regular file")
        if st.st_size < 64:
            raise ProductionAnalysisError("RUNNER_BINARY_INVALID", "Pinned Codex binary is truncated")
        hasher = hashlib.sha256()
        first = os.read(fd, 65536)
        header = first[:64]
        expected_machine = {"x86_64": 62, "aarch64": 183}[expected_arch]
        if (
            len(header) < 64
            or not header.startswith(b"\x7fELF\x02\x01")
            or int.from_bytes(header[18:20], "little") != expected_machine
        ):
            raise ProductionAnalysisError(
                "RUNNER_BINARY_ARCH_MISMATCH",
                f"Runner binary is not a valid Linux ELF64 {expected_arch} executable",
            )
        hasher.update(first)
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            hasher.update(chunk)
        digest = hasher.hexdigest()
    finally:
        os.close(fd)
    if digest != expected_sha256:
        raise ProductionAnalysisError(
            "RUNNER_BINARY_SHA256_MISMATCH",
            "Runner binary SHA-256 does not match verified 1b-0 pin",
            details={"expected": expected_sha256, "actual": digest},
        )
    return digest


def build_production_codex_argv(
    *,
    codex_bin: str = "/bin/codex",
    schema_path: str = "/schema/result.json",
    output_path: str = "/out/result.json",
    model_id: str | None = None,
) -> tuple[str, ...]:
    """Build the verified 1b-0 Codex 0.128.0 non-interactive read-only stdin-only argv."""
    clean_bin = _validate_clean_abs_path(codex_bin, label="codex_bin")
    clean_schema = _validate_clean_abs_path(schema_path, label="schema_path")
    clean_out = _validate_clean_abs_path(output_path, label="output_path")
    argv: list[str] = [
        clean_bin,
        "exec",
        *PINNED_CODEX_BASELINE_FLAGS,
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--output-schema",
        clean_schema,
        "--output-last-message",
        clean_out,
    ]
    if model_id is not None:
        if not isinstance(model_id, str) or not SAFE_MODEL_ID_RE.fullmatch(model_id) or "latest" in model_id.lower():
            raise ProductionAnalysisError("INVALID_MODEL_ID", f"model_id must be fixed and safe: {model_id!r}")
        argv.extend(["--model", model_id])
    argv.append("-")
    return tuple(argv)


def validate_production_codex_argv(
    argv: Sequence[str],
    *,
    expected_codex_bin: str = "/bin/codex",
    expected_schema_path: str = "/schema/result.json",
    expected_output_path: str = "/out/result.json",
    real_account_labels: Sequence[str] = (),
) -> None:
    """Strictly verify Codex 0.128.0 argv matches the 1b-0 real-machine verified baseline."""
    expected_prefix = [
        expected_codex_bin,
        "exec",
        *PINNED_CODEX_BASELINE_FLAGS,
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--output-schema",
        expected_schema_path,
        "--output-last-message",
        expected_output_path,
    ]
    base_len = len(expected_prefix) + 1
    if not isinstance(argv, (list, tuple)) or len(argv) not in {base_len, base_len + 2}:
        raise ProductionAnalysisError("INVALID_CLI_ARGV", "CLI argv length does not match verified Codex 0.128.0 baseline")
    if any(not isinstance(item, str) or not item for item in argv):
        raise ProductionAnalysisError("INVALID_CLI_ARGV", "CLI argv items must be non-empty strings")
    for token in argv:
        flag = token.split("=", 1)[0]
        if flag in _FORBIDDEN_CLI_FLAGS:
            raise ProductionAnalysisError("FORBIDDEN_CLI_FLAG", f"Forbidden CLI flag in argv: {flag}")
    if list(argv[: len(expected_prefix)]) != expected_prefix:
        raise ProductionAnalysisError(
            "INVALID_CLI_ARGV",
            "CLI argv does not match verified Codex 0.128.0 ephemeral/no-user-config/no-history/no-bundled-skills baseline",
        )
    if argv[-1] != "-":
        raise ProductionAnalysisError("INVALID_CLI_ARGV", "CLI must read task input strictly from stdin via trailing '-'")
    if len(argv) == base_len + 2:
        if argv[len(expected_prefix)] != "--model":
            raise ProductionAnalysisError("INVALID_CLI_ARGV", "Only optional '--model <pinned_id>' is allowed before '-'")
        model_id = argv[len(expected_prefix) + 1]
        if not SAFE_MODEL_ID_RE.fullmatch(model_id) or "latest" in model_id.lower():
            raise ProductionAnalysisError("INVALID_MODEL_ID", f"model_id must be fixed and safe: {model_id!r}")
        validate_egress_payload(
            {"model": model_id},
            context="cli_metadata",
            forbidden_literals=real_account_labels,
        )


@dataclass(frozen=True)
class ProductionModeBUnitConfig:
    """Verified 1b-0 Mode B systemd worker template configuration."""

    limits: SandboxResourceLimits
    loopback_port: int = PRODUCTION_DEFAULT_LOOPBACK_PORT
    uid: int = PRODUCTION_SANDBOX_UID
    gid: int = PRODUCTION_SANDBOX_GID
    root_image: str | None = PRODUCTION_DEFAULT_ROOT_IMAGE
    root_image_options: str = PRODUCTION_DEFAULT_ROOT_IMAGE_OPTIONS
    root_directory: str | None = None
    jobs_host_root: str = PRODUCTION_DEFAULT_JOBS_HOST_ROOT
    proxy_socket_host_root: str | None = None
    out_tmpfs_size: str = PRODUCTION_OUT_TMPFS_DEFAULT_SIZE
    adapter_bin: str = PRODUCTION_DEFAULT_ENTRYPOINT
    pass_adapter_args: bool = True
    unit_template: str = PRODUCTION_MODE_B_UNIT_TEMPLATE_DEFAULT

    def validate(self) -> None:
        try:
            self.limits.validate()
        except Trial1b0Error as exc:
            raise ProductionAnalysisError(exc.code, exc.message, details=exc.details) from exc
        if self.limits.runtime_max_sec != PRODUCTION_RUNTIME_MAX_SEC:
            raise ProductionAnalysisError(
                "INVALID_TIMEOUT_LIMIT",
                f"Production Mode B RuntimeMaxSec must be {PRODUCTION_RUNTIME_MAX_SEC}s",
            )
        if self.limits.timeout_stop_sec != PRODUCTION_TIMEOUT_STOP_SEC:
            raise ProductionAnalysisError(
                "INVALID_TIMEOUT_LIMIT",
                f"Production Mode B TimeoutStopSec must be {PRODUCTION_TIMEOUT_STOP_SEC}s",
            )
        if (
            not isinstance(self.loopback_port, int)
            or isinstance(self.loopback_port, bool)
            or not (1024 <= self.loopback_port <= 65535)
        ):
            raise ProductionAnalysisError("INVALID_LOOPBACK_PORT", "loopback_port must be in 1024..65535")
        if not isinstance(self.uid, int) or isinstance(self.uid, bool) or self.uid <= 0:
            raise ProductionAnalysisError("INVALID_SANDBOX_UID", "Sandbox UID must be a non-root positive integer")
        if not isinstance(self.gid, int) or isinstance(self.gid, bool) or self.gid <= 0:
            raise ProductionAnalysisError("INVALID_SANDBOX_GID", "Sandbox GID must be a non-root positive integer")
        if (self.root_image is None) == (self.root_directory is None):
            raise ProductionAnalysisError(
                "INVALID_ROOT_CONFIG",
                "Exactly one of root_image or root_directory must be configured",
            )
        if self.root_image is not None:
            clean_img = _validate_clean_abs_path(self.root_image, label="root_image")
            if clean_img == "/":
                raise ProductionAnalysisError("INVALID_ROOT_CONFIG", "root_image must point to a squashfs image file")
            if self.root_image_options != PRODUCTION_DEFAULT_ROOT_IMAGE_OPTIONS:
                raise ProductionAnalysisError(
                    "INVALID_ROOT_IMAGE_OPTIONS",
                    f"root_image_options must be {PRODUCTION_DEFAULT_ROOT_IMAGE_OPTIONS!r}",
                )
        if self.root_directory is not None:
            clean_dir = _validate_clean_abs_path(self.root_directory, label="root_directory")
            if clean_dir == "/":
                raise ProductionAnalysisError("INVALID_ROOT_CONFIG", "root_directory must not be '/'")
        jobs_root = _validate_clean_abs_path(self.jobs_host_root, label="jobs_host_root")
        if not any(jobs_root.startswith(prefix) for prefix in _ALLOWED_HOST_ROOT_PREFIXES):
            raise ProductionAnalysisError(
                "INVALID_JOBS_HOST_ROOT",
                "jobs_host_root must reside under /var/lib/om-analysis/ or /run/",
            )
        if self.proxy_socket_host_root is not None:
            proxy_root = _validate_clean_abs_path(self.proxy_socket_host_root, label="proxy_socket_host_root")
            if not any(proxy_root.startswith(prefix) for prefix in _ALLOWED_HOST_ROOT_PREFIXES):
                raise ProductionAnalysisError(
                    "INVALID_PROXY_SOCKET_ROOT",
                    "proxy_socket_host_root must reside under /var/lib/om-analysis/ or /run/",
                )
        try:
            tmpfs_bytes = parse_systemd_bytes(self.out_tmpfs_size)
        except Trial1b0Error as exc:
            raise ProductionAnalysisError("INVALID_OUT_TMPFS_SIZE", exc.message) from exc
        if tmpfs_bytes < 1024 * 1024 or tmpfs_bytes > 256 * 1024 * 1024:
            raise ProductionAnalysisError(
                "INVALID_OUT_TMPFS_SIZE",
                "out_tmpfs_size must be between 1M and 256M",
            )
        _validate_restricted_entrypoint_path(self.adapter_bin, label="adapter_bin")
        if not isinstance(self.pass_adapter_args, bool):
            raise ProductionAnalysisError("INVALID_EXEC_START", "pass_adapter_args must be a boolean")
        validate_mode_b_unit_template(self.unit_template)


def render_production_mode_b_service_unit(config: ProductionModeBUnitConfig) -> str:
    """Render the production Mode B systemd template aligned with the verified 1b-0/ECS Linux baseline."""
    config.validate()
    jobs_root = _validate_clean_abs_path(config.jobs_host_root, label="jobs_host_root")
    proxy_root = (
        _validate_clean_abs_path(config.proxy_socket_host_root, label="proxy_socket_host_root")
        if config.proxy_socket_host_root is not None
        else None
    )
    proxy_bind_src = f"{jobs_root}/%i/proxy" if proxy_root is None else f"{proxy_root}/%i/proxy"
    adapter_bin = _validate_restricted_entrypoint_path(config.adapter_bin, label="adapter_bin")

    if config.root_image is not None:
        root_img = _validate_clean_abs_path(config.root_image, label="root_image")
        root_dir = None
        root_lines = [
            f"RootImage={root_img}",
            f"RootImageOptions={config.root_image_options}",
        ]
    else:
        assert config.root_directory is not None
        root_img = None
        root_dir = _validate_clean_abs_path(config.root_directory, label="root_directory")
        root_lines = [f"RootDirectory={root_dir}"]

    if config.pass_adapter_args:
        exec_start = (
            f"{adapter_bin} --mode loopback-uds --loopback-port {config.loopback_port} "
            f"--input /input/request.json --output /out/result.json --socket {PRODUCTION_SANDBOX_SOCKET_PATH}"
        )
    else:
        exec_start = adapter_bin

    lines = [
        "[Unit]",
        "Description=Options Monitor isolated analysis sandbox (%i, mode_b_production)",
        "PartOf=omanalysis.slice",
        "",
        "[Service]",
        "Type=exec",
        "Slice=omanalysis.slice",
        f"User={config.uid}",
        f"Group={config.gid}",
        *root_lines,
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
        "SystemCallArchitectures=native",
        f"SystemCallFilter={PRODUCTION_SYSCALL_DENY_SPEC}",
        f"SystemCallFilter={PRODUCTION_SYSCALL_ALLOW_SPEC}",
        f"RestrictAddressFamilies={PRODUCTION_MODE_B_ADDRESS_FAMILIES}",
        "IPAddressDeny=any",
        "IPAddressAllow=localhost",
        f"BindReadOnlyPaths={jobs_root}/%i/input:/input",
        f"BindPaths={jobs_root}/%i/out:/out",
        f"BindPaths={proxy_bind_src}:{PRODUCTION_SANDBOX_PROXY_DIR}:norbind",
        f"TemporaryFileSystem=/out/tmp:rw,nosuid,nodev,noexec,size={config.out_tmpfs_size}",
        "ReadWritePaths=/out",
        "Environment=HOME=/out/home TMPDIR=/out/tmp",
        f"ExecStart={exec_start}",
        "StandardInput=null",
        "StandardOutput=null",
        "StandardError=null",
        "LimitCORE=0",
        f"LimitFSIZE={config.limits.file_max}",
        f"MemoryHigh={config.limits.memory_high}",
        f"MemoryMax={config.limits.memory_max}",
        "MemorySwapMax=0",
        f"CPUQuota={config.limits.cpu_quota}",
        f"TasksMax={config.limits.tasks_max}",
        f"RuntimeMaxSec={config.limits.runtime_max_sec}s",
        f"TimeoutStopSec={config.limits.timeout_stop_sec}s",
        "KillMode=control-group",
        "KillSignal=SIGTERM",
        "SendSIGKILL=yes",
        "FinalKillSignal=SIGKILL",
        "Restart=no",
        "",
    ]
    unit_text = "\n".join(lines)
    validate_production_mode_b_service_unit(
        unit_text,
        expected_uid=config.uid,
        expected_gid=config.gid,
        expected_loopback_port=config.loopback_port if config.pass_adapter_args else None,
        expected_root_image=root_img,
        expected_root_directory=root_dir,
        expected_jobs_host_root=jobs_root,
        expected_proxy_socket_host_root=proxy_root,
        expected_adapter_bin=adapter_bin,
    )
    return unit_text


def _parse_service_section(unit_text: str) -> dict[str, list[str]]:
    if not isinstance(unit_text, str) or not unit_text.strip():
        raise ProductionAnalysisError("EMPTY_UNIT_TEXT", "Systemd unit text is empty")
    if UNRESOLVED_PLACEHOLDER_RE.search(unit_text):
        raise ProductionAnalysisError(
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
        if current == "Service":
            if "=" not in line:
                raise ProductionAnalysisError("MALFORMED_UNIT_LINE", f"Malformed systemd directive: {line!r}")
            key, val = line.split("=", 1)
            entries.setdefault(key.strip(), []).append(val.strip())
    if not entries:
        raise ProductionAnalysisError("MISSING_UNIT_SECTION", "Missing or empty [Service] section")
    return entries


_REQUIRED_PRODUCTION_SERVICE_EXACT: dict[str, str] = {
    "Type": "exec",
    "Slice": "omanalysis.slice",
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
    "SystemCallArchitectures": "native",
    "RestrictAddressFamilies": PRODUCTION_MODE_B_ADDRESS_FAMILIES,
    "IPAddressDeny": "any",
    "IPAddressAllow": "localhost",
    "ReadWritePaths": "/out",
    "Environment": "HOME=/out/home TMPDIR=/out/tmp",
    "StandardInput": "null",
    "StandardOutput": "null",
    "StandardError": "null",
    "LimitCORE": "0",
    "MemorySwapMax": "0",
    "RuntimeMaxSec": f"{PRODUCTION_RUNTIME_MAX_SEC}s",
    "TimeoutStopSec": f"{PRODUCTION_TIMEOUT_STOP_SEC}s",
    "KillMode": "control-group",
    "KillSignal": "SIGTERM",
    "SendSIGKILL": "yes",
    "FinalKillSignal": "SIGKILL",
    "Restart": "no",
}


def validate_production_mode_b_service_unit(
    unit_text: str,
    *,
    expected_uid: int = PRODUCTION_SANDBOX_UID,
    expected_gid: int = PRODUCTION_SANDBOX_GID,
    expected_loopback_port: int | None = None,
    expected_root_image: str | None = PRODUCTION_DEFAULT_ROOT_IMAGE,
    expected_root_directory: str | None = None,
    expected_jobs_host_root: str = PRODUCTION_DEFAULT_JOBS_HOST_ROOT,
    expected_proxy_socket_host_root: str | None = None,
    expected_adapter_bin: str | None = None,
) -> dict[str, list[str]]:
    """Fail-closed static validation of the production Mode B systemd worker unit."""
    svc = _parse_service_section(unit_text)

    for forbidden in _FORBIDDEN_UNIT_DIRECTIVES:
        if forbidden in svc:
            raise ProductionAnalysisError("FORBIDDEN_UNIT_DIRECTIVE", f"Worker unit must not declare {forbidden}")

    for key, expected_val in _REQUIRED_PRODUCTION_SERVICE_EXACT.items():
        if svc.get(key) != [expected_val]:
            raise ProductionAnalysisError(
                "UNIT_HARDENING_MISMATCH",
                f"Expected {key}={expected_val!r}, got {svc.get(key)!r}",
            )

    if svc.get("User") != [str(expected_uid)] or svc.get("Group") != [str(expected_gid)]:
        raise ProductionAnalysisError(
            "UNIT_IDENTITY_MISMATCH",
            f"Expected User={expected_uid} Group={expected_gid}, got User={svc.get('User')!r} Group={svc.get('Group')!r}",
        )

    has_root_image = "RootImage" in svc
    has_root_directory = "RootDirectory" in svc
    if has_root_image and has_root_directory:
        raise ProductionAnalysisError(
            "UNIT_ROOT_MISMATCH",
            "Worker unit must not declare both RootImage and RootDirectory",
        )
    if not has_root_image and not has_root_directory:
        raise ProductionAnalysisError(
            "UNIT_ROOT_MISMATCH",
            "Worker unit must declare either RootImage (with RootImageOptions=root:ro) or RootDirectory",
        )
    if expected_root_directory is not None:
        if has_root_image or "RootImageOptions" in svc:
            raise ProductionAnalysisError(
                "UNIT_ROOT_MISMATCH",
                "Expected RootDirectory mode, but RootImage/RootImageOptions was declared",
            )
        if svc.get("RootDirectory") != [expected_root_directory]:
            raise ProductionAnalysisError(
                "UNIT_ROOT_MISMATCH",
                f"Expected RootDirectory={expected_root_directory!r}, got {svc.get('RootDirectory')!r}",
            )
    elif has_root_image:
        if len(svc["RootImage"]) != 1:
            raise ProductionAnalysisError("UNIT_ROOT_MISMATCH", "Expected single RootImage directive")
        img_val = _validate_clean_abs_path(svc["RootImage"][0], label="RootImage")
        if img_val == "/":
            raise ProductionAnalysisError("UNIT_ROOT_MISMATCH", "RootImage must point to a squashfs image file")
        if expected_root_image is not None and svc["RootImage"] != [expected_root_image]:
            raise ProductionAnalysisError(
                "UNIT_ROOT_MISMATCH",
                f"Expected RootImage={expected_root_image!r}, got {svc.get('RootImage')!r}",
            )
        if svc.get("RootImageOptions") != [PRODUCTION_DEFAULT_ROOT_IMAGE_OPTIONS]:
            raise ProductionAnalysisError(
                "UNIT_ROOT_MISMATCH",
                f"RootImage requires RootImageOptions={PRODUCTION_DEFAULT_ROOT_IMAGE_OPTIONS!r}, "
                f"got {svc.get('RootImageOptions')!r}",
            )
    else:
        if expected_root_image is not None:
            raise ProductionAnalysisError(
                "UNIT_ROOT_MISMATCH",
                f"Expected RootImage={expected_root_image!r}, got RootDirectory={svc.get('RootDirectory')!r}",
            )
        if "RootImageOptions" in svc:
            raise ProductionAnalysisError("UNIT_ROOT_MISMATCH", "RootImageOptions is invalid without RootImage")
        if len(svc["RootDirectory"]) != 1:
            raise ProductionAnalysisError("UNIT_ROOT_MISMATCH", "Expected single RootDirectory directive")
        dir_val = _validate_clean_abs_path(svc["RootDirectory"][0], label="RootDirectory")
        if dir_val == "/":
            raise ProductionAnalysisError("UNIT_ROOT_MISMATCH", "RootDirectory must not be '/'")

    # Exact two-line SystemCallFilter order: explicitly reject systemd 255.4 ignored wildcard io_uring_*,
    # then verify baseline deny list (with explicit io_uring_setup/enter/register) followed by allowed network syscalls.
    syscall_filters = svc.get("SystemCallFilter", [])
    if any(token == "io_uring_*" or "io_uring_*" in token for line in syscall_filters for token in line.split()):
        raise ProductionAnalysisError(
            "UNIT_SYSCALL_WILDCARD_FORBIDDEN",
            "Wildcard 'io_uring_*' is silently ignored by systemd 255.4; list io_uring_setup io_uring_enter io_uring_register explicitly",
        )
    if syscall_filters != [PRODUCTION_SYSCALL_DENY_SPEC, PRODUCTION_SYSCALL_ALLOW_SPEC]:
        raise ProductionAnalysisError(
            "UNIT_SYSCALL_FILTER_MISMATCH",
            "SystemCallFilter must deny baseline groups first and append only the verified network syscall list",
        )

    # Bind mounts: read-only /input; writable /out; directory-level /proxy:norbind (never single-file BindReadOnlyPaths model.sock).
    expected_ro = [f"{expected_jobs_host_root}/%i/input:/input"]
    if svc.get("BindReadOnlyPaths") != expected_ro:
        raise ProductionAnalysisError(
            "UNIT_BIND_MISMATCH",
            f"BindReadOnlyPaths mismatch: {svc.get('BindReadOnlyPaths')!r}",
        )
    expected_proxy_bind_src = (
        f"{expected_jobs_host_root}/%i/proxy"
        if expected_proxy_socket_host_root is None
        else f"{expected_proxy_socket_host_root}/%i/proxy"
    )
    expected_rw_binds = [
        f"{expected_jobs_host_root}/%i/out:/out",
        f"{expected_proxy_bind_src}:{PRODUCTION_SANDBOX_PROXY_DIR}:norbind",
    ]
    if svc.get("BindPaths") != expected_rw_binds:
        raise ProductionAnalysisError(
            "UNIT_BIND_MISMATCH",
            f"BindPaths mismatch: {svc.get('BindPaths')!r}",
        )
    tmpfs_entries = svc.get("TemporaryFileSystem", [])
    if len(tmpfs_entries) != 1 or not tmpfs_entries[0].startswith("/out/tmp:rw,nosuid,nodev,noexec,size="):
        raise ProductionAnalysisError(
            "UNIT_TMPFS_MISMATCH",
            f"TemporaryFileSystem must mount /out/tmp with rw,nosuid,nodev,noexec,size=<N>: {tmpfs_entries!r}",
        )
    tmpfs_size_str = tmpfs_entries[0].split("size=", 1)[1]
    try:
        tmpfs_bytes = parse_systemd_bytes(tmpfs_size_str)
    except Trial1b0Error as exc:
        raise ProductionAnalysisError("UNIT_TMPFS_MISMATCH", exc.message) from exc
    if tmpfs_bytes < 1024 * 1024 or tmpfs_bytes > 256 * 1024 * 1024:
        raise ProductionAnalysisError("UNIT_TMPFS_MISMATCH", "TemporaryFileSystem size out of bounds (1M..256M)")

    # Resource bounds
    for req_key in ("LimitFSIZE", "MemoryHigh", "MemoryMax", "CPUQuota", "TasksMax"):
        if len(svc.get(req_key, [])) != 1:
            raise ProductionAnalysisError("MISSING_RESOURCE_LIMIT", f"Expected single {req_key} directive")
    try:
        mem_high = parse_systemd_bytes(svc["MemoryHigh"][0])
        mem_max = parse_systemd_bytes(svc["MemoryMax"][0])
        parse_systemd_bytes(svc["LimitFSIZE"][0])
        parse_cpu_quota_pct(svc["CPUQuota"][0])
    except Trial1b0Error as exc:
        raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", exc.message) from exc
    if mem_high >= mem_max:
        raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", "MemoryHigh must be strictly less than MemoryMax")
    try:
        tasks_max = int(svc["TasksMax"][0])
    except ValueError as exc:
        raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", "TasksMax must be an integer") from exc
    if tasks_max < 4:
        raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", "TasksMax must be >= 4")

    # ExecStart verification: restricted absolute entrypoint inside read-only root,
    # either bare image script (e.g. /entry.sh) or full Mode B loopback-uds arguments targeting /proxy/model.sock.
    exec_vals = svc.get("ExecStart", [])
    if len(exec_vals) != 1:
        raise ProductionAnalysisError("INVALID_EXEC_START", "Expected single ExecStart directive")
    tokens = exec_vals[0].split()
    if not tokens:
        raise ProductionAnalysisError("MODE_B_EXEC_VIOLATION", "Empty ExecStart directive")
    entrypoint = _validate_restricted_entrypoint_path(tokens[0], label="ExecStart")
    if expected_adapter_bin is not None and entrypoint != expected_adapter_bin:
        raise ProductionAnalysisError(
            "MODE_B_EXEC_VIOLATION",
            f"ExecStart entrypoint mismatch: expected {expected_adapter_bin!r}, got {entrypoint!r}",
        )
    if len(tokens) == 1:
        if expected_loopback_port is not None:
            raise ProductionAnalysisError(
                "MODE_B_EXEC_VIOLATION",
                f"Expected --loopback-port {expected_loopback_port} in ExecStart, got bare entrypoint {entrypoint!r}",
            )
    elif len(tokens) == 11:
        if (
            tokens[1:3] != ["--mode", "loopback-uds"]
            or tokens[3] != "--loopback-port"
            or tokens[5:]
            != [
                "--input",
                "/input/request.json",
                "--output",
                "/out/result.json",
                "--socket",
                PRODUCTION_SANDBOX_SOCKET_PATH,
            ]
        ):
            raise ProductionAnalysisError("MODE_B_EXEC_VIOLATION", f"Unexpected Mode B ExecStart: {exec_vals[0]!r}")
        try:
            port = int(tokens[4])
        except ValueError as exc:
            raise ProductionAnalysisError("INVALID_LOOPBACK_PORT", "Loopback port in ExecStart must be an integer") from exc
        if not (1024 <= port <= 65535):
            raise ProductionAnalysisError("INVALID_LOOPBACK_PORT", "Loopback port out of 1024..65535 range")
        if expected_loopback_port is not None and port != expected_loopback_port:
            raise ProductionAnalysisError(
                "MODE_B_EXEC_VIOLATION",
                f"Loopback port mismatch: expected {expected_loopback_port}, got {port}",
            )
    else:
        raise ProductionAnalysisError("MODE_B_EXEC_VIOLATION", f"Unexpected Mode B ExecStart: {exec_vals[0]!r}")
    return svc


__all__ = [
    "ANALYSIS_RESULT_SCHEMA_VERSION",
    "ANALYSIS_RESULT_V1_SCHEMA",
    "DUMMY_API_KEY_PLACEHOLDER",
    "PINNED_CODEX_ARCH",
    "PINNED_CODEX_BASELINE_FLAGS",
    "PINNED_CODEX_BINARY_SHA256",
    "PINNED_CODEX_CLI_NAME",
    "PINNED_CODEX_LIBC",
    "PINNED_CODEX_VERSION",
    "PRODUCTION_ALLOWED_NETWORK_SYSCALLS",
    "PRODUCTION_DEFAULT_ENTRYPOINT",
    "PRODUCTION_DEFAULT_JOBS_HOST_ROOT",
    "PRODUCTION_DEFAULT_LOOPBACK_PORT",
    "PRODUCTION_DEFAULT_ROOT_IMAGE",
    "PRODUCTION_DEFAULT_ROOT_IMAGE_OPTIONS",
    "PRODUCTION_DENIED_SYSCALL_GROUPS",
    "PRODUCTION_ENTRY_ENABLED_DEFAULT",
    "PRODUCTION_MODE_B_ADDRESS_FAMILIES",
    "PRODUCTION_MODE_B_UNIT_TEMPLATE_DEFAULT",
    "PRODUCTION_OUT_TMPFS_DEFAULT_SIZE",
    "PRODUCTION_RUNTIME_MAX_SEC",
    "PRODUCTION_SANDBOX_GID",
    "PRODUCTION_SANDBOX_PROXY_DIR",
    "PRODUCTION_SANDBOX_SOCKET_PATH",
    "PRODUCTION_SANDBOX_UID",
    "PRODUCTION_SYSCALL_ALLOW_SPEC",
    "PRODUCTION_SYSCALL_DENY_SPEC",
    "PRODUCTION_TIMEOUT_STOP_SEC",
    "ProductionAnalysisError",
    "ProductionModeBUnitConfig",
    "SandboxResourceLimits",
    "SliceResourceLimits",
    "build_production_codex_argv",
    "format_mode_b_unit_name",
    "render_om_analysis_slice_unit",
    "render_production_mode_b_service_unit",
    "validate_mode_b_unit_template",
    "validate_production_codex_argv",
    "validate_production_mode_b_service_unit",
    "validate_rendered_slice_unit",
    "validate_trial_run_id",
    "verify_pinned_codex_binary_file",
]
