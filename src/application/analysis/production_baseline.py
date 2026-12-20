"""Phase 1b-1 verified 1b-0 production baseline, Codex 0.128.0 argv contract, and Mode B systemd template."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import math
import os
from pathlib import Path
import re
import stat
from typing import Any

from src.application.analysis.contracts import (
    ALLOWED_ACCOUNT_ALIASES,
    ALLOWED_MARKETS,
    SNAPSHOT_SCHEMA_VERSION,
    format_utc_iso,
    is_sha256_hex,
    load_strict_json_bytes,
    parse_utc_timestamp,
    reject_forbidden_literals,
)


ANALYSIS_RESULT_SCHEMA_VERSION = "om.analysis.result.v1"
DUMMY_API_KEY_PLACEHOLDER = "dummy"

RUN_ID_32HEX_RE = re.compile(r"^[0-9a-f]{32}$")
SAFE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{1,127}$")
SYSTEMD_SIZE_RE = re.compile(r"^[1-9][0-9]*(?:[KMG])?$")
SYSTEMD_CPU_QUOTA_RE = re.compile(r"^[1-9][0-9]*%$")
UNRESOLVED_PLACEHOLDER_RE = re.compile(r"@[A-Z0-9_]+@")
FACT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9_%./-]{1,32}$")

ALLOWED_LINUX_ARCHES = frozenset({"x86_64", "aarch64"})
ALLOWED_RESULT_KINDS = frozenset({"weekly", "instant"})


PRODUCTION_ENTRY_ENABLED_DEFAULT = True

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


def validate_trial_run_id(run_id: Any) -> str:
    """Validate 32-char lowercase hex run_id."""
    if not isinstance(run_id, str) or not RUN_ID_32HEX_RE.fullmatch(run_id):
        raise ProductionAnalysisError(
            "INVALID_TRIAL_RUN_ID",
            "run_id must be exactly 32 lowercase hexadecimal characters",
        )
    return run_id


def parse_systemd_bytes(spec: str) -> int:
    """Parse a positive systemd byte size (integer with optional K/M/G suffix) into bytes."""
    if not isinstance(spec, str) or not SYSTEMD_SIZE_RE.fullmatch(spec):
        raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", f"Invalid systemd byte size: {spec!r}")
    multipliers = {"K": 1024, "M": 1024**2, "G": 1024**3}
    if spec[-1] in multipliers:
        return int(spec[:-1]) * multipliers[spec[-1]]
    return int(spec)


def parse_cpu_quota_pct(spec: str) -> int:
    if not isinstance(spec, str) or not SYSTEMD_CPU_QUOTA_RE.fullmatch(spec):
        raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", f"Invalid systemd CPUQuota: {spec!r}")
    return int(spec[:-1])


@dataclass(frozen=True)
class SandboxResourceLimits:
    """Explicit worker resource bounds."""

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
            raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", "file_max must be at least 65536 bytes")
        if mem_high_bytes >= mem_max_bytes:
            raise ProductionAnalysisError(
                "INVALID_RESOURCE_LIMIT",
                f"MemoryHigh ({self.memory_high}) must be strictly less than MemoryMax ({self.memory_max})",
            )
        if cpu_pct <= 0:
            raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", "CPUQuota must be positive")
        if not isinstance(self.tasks_max, int) or isinstance(self.tasks_max, bool) or self.tasks_max < 4:
            raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", "TasksMax must be an integer >= 4")
        if self.runtime_max_sec != 175:
            raise ProductionAnalysisError("INVALID_TIMEOUT_LIMIT", "RuntimeMaxSec must be fixed at 175s")
        if self.timeout_stop_sec != 5:
            raise ProductionAnalysisError("INVALID_TIMEOUT_LIMIT", "TimeoutStopSec must be fixed at 5s")


@dataclass(frozen=True)
class SliceResourceLimits:
    """Top-level omanalysis.slice resource ceiling."""

    memory_high: str
    memory_max: str
    cpu_quota: str
    tasks_max: int

    def validate(self, worker: SandboxResourceLimits | None = None) -> None:
        slice_high = parse_systemd_bytes(self.memory_high)
        slice_max = parse_systemd_bytes(self.memory_max)
        slice_cpu = parse_cpu_quota_pct(self.cpu_quota)
        if slice_high >= slice_max:
            raise ProductionAnalysisError(
                "INVALID_SLICE_LIMIT",
                f"Slice MemoryHigh ({self.memory_high}) must be strictly less than MemoryMax ({self.memory_max})",
            )
        if not isinstance(self.tasks_max, int) or isinstance(self.tasks_max, bool) or self.tasks_max < 8:
            raise ProductionAnalysisError("INVALID_SLICE_LIMIT", "Slice TasksMax must be an integer >= 8")
        if worker is not None:
            worker.validate()
            if parse_systemd_bytes(worker.memory_max) > slice_max:
                raise ProductionAnalysisError("WORKER_EXCEEDS_SLICE", "Worker MemoryMax exceeds slice MemoryMax")
            if parse_systemd_bytes(worker.memory_high) > slice_high:
                raise ProductionAnalysisError("WORKER_EXCEEDS_SLICE", "Worker MemoryHigh exceeds slice MemoryHigh")
            if parse_cpu_quota_pct(worker.cpu_quota) > slice_cpu:
                raise ProductionAnalysisError("WORKER_EXCEEDS_SLICE", "Worker CPUQuota exceeds slice CPUQuota")
            if worker.tasks_max > self.tasks_max:
                raise ProductionAnalysisError("WORKER_EXCEEDS_SLICE", "Worker TasksMax exceeds slice TasksMax")


def render_om_analysis_slice_unit(limits: SliceResourceLimits) -> str:
    """Render standalone omanalysis.slice unit."""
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


def _parse_unit_section(unit_text: str, section_name: str) -> dict[str, list[str]]:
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
        if current == section_name:
            if "=" not in line:
                raise ProductionAnalysisError("MALFORMED_UNIT_LINE", f"Malformed systemd directive: {line!r}")
            key, val = line.split("=", 1)
            entries.setdefault(key.strip(), []).append(val.strip())
    if not entries:
        raise ProductionAnalysisError("MISSING_UNIT_SECTION", f"Missing or empty [{section_name}] section")
    return entries


def validate_rendered_slice_unit(
    slice_text: str,
    *,
    worker_limits: SandboxResourceLimits | None = None,
) -> dict[str, list[str]]:
    """Fail-closed static validation of omanalysis.slice."""
    sl = _parse_unit_section(slice_text, "Slice")
    for key in ("MemoryAccounting", "CPUAccounting", "TasksAccounting"):
        if sl.get(key) != ["yes"]:
            raise ProductionAnalysisError("SLICE_ACCOUNTING_MISSING", f"Slice requires {key}=yes")
    if sl.get("MemorySwapMax") != ["0"]:
        raise ProductionAnalysisError("SLICE_SWAP_ENABLED", "Slice requires MemorySwapMax=0")
    for req_key in ("MemoryHigh", "MemoryMax", "CPUQuota", "TasksMax"):
        if len(sl.get(req_key, [])) != 1:
            raise ProductionAnalysisError("MISSING_SLICE_LIMIT", f"Slice requires single {req_key}")
    limits = SliceResourceLimits(
        memory_high=sl["MemoryHigh"][0],
        memory_max=sl["MemoryMax"][0],
        cpu_quota=sl["CPUQuota"][0],
        tasks_max=int(sl["TasksMax"][0]),
    )
    limits.validate(worker=worker_limits)
    return sl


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
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", f"{path} must be an object")
    keys = set(obj.keys())
    extra = sorted(keys - required)
    missing = sorted(required - keys)
    if extra:
        raise ProductionAnalysisError("RESULT_SCHEMA_EXTRA_KEYS", f"{path} has extra keys: {extra}")
    if missing:
        raise ProductionAnalysisError("RESULT_SCHEMA_MISSING_KEYS", f"{path} is missing keys: {missing}")
    return obj


def _check_bounded_text(value: Any, *, min_len: int, max_len: int, path: str) -> str:
    if not isinstance(value, str):
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", f"{path} must be a string")
    if len(value.strip()) < min_len or len(value) > max_len:
        raise ProductionAnalysisError(
            "RESULT_SCHEMA_LENGTH_INVALID",
            f"{path} length must be within {min_len}..{max_len}",
        )
    return value


def _check_evidence_item(item: Any, *, path: str) -> None:
    obj = _check_exact_keys(item, {"fact_id", "value", "unit"}, path=path)
    fact_id = obj["fact_id"]
    if not isinstance(fact_id, str) or not FACT_ID_RE.fullmatch(fact_id):
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", f"{path}.fact_id is invalid")
    val = obj["value"]
    if isinstance(val, bool) or not isinstance(val, (int, float, Decimal)):
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", f"{path}.value must be a finite number")
    if isinstance(val, float) and not math.isfinite(val):
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", f"{path}.value must be finite")
    try:
        dec = Decimal(str(val))
    except InvalidOperation as exc:
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", f"{path}.value is not a valid decimal") from exc
    if not dec.is_finite():
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", f"{path}.value must be finite")
    unit = obj["unit"]
    if not isinstance(unit, str) or not UNIT_RE.fullmatch(unit):
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", f"{path}.unit is invalid")


def validate_result_v1_payload(
    payload: Any,
    *,
    expected_run_id: str | None = None,
    expected_kind: str | None = None,
    expected_scope: Mapping[str, Any] | None = None,
    expected_snapshot_sha256: str | None = None,
    real_account_labels: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate an om.analysis.result.v1 JSON object."""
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
        raise ProductionAnalysisError("RESULT_SCHEMA_VERSION_MISMATCH", "schema_version must be om.analysis.result.v1")
    run_id = validate_trial_run_id(root["run_id"])
    if expected_run_id is not None and run_id != expected_run_id:
        raise ProductionAnalysisError("RESULT_RUN_ID_MISMATCH", f"run_id mismatch: {run_id!r} != {expected_run_id!r}")

    kind = root["kind"]
    if kind not in ALLOWED_RESULT_KINDS:
        raise ProductionAnalysisError("RESULT_KIND_INVALID", f"Invalid kind: {kind!r}")
    if expected_kind is not None and kind != expected_kind:
        raise ProductionAnalysisError("RESULT_KIND_MISMATCH", f"kind mismatch: {kind!r} != {expected_kind!r}")

    scope = _check_exact_keys(
        root["scope"],
        {"account_alias", "market", "as_of", "schema_version"},
        path="result.scope",
    )
    if scope["account_alias"] not in ALLOWED_ACCOUNT_ALIASES:
        raise ProductionAnalysisError("RESULT_SCOPE_INVALID", "Invalid scope.account_alias")
    if scope["market"] not in ALLOWED_MARKETS:
        raise ProductionAnalysisError("RESULT_SCOPE_INVALID", "Invalid scope.market")
    if scope["schema_version"] != SNAPSHOT_SCHEMA_VERSION:
        raise ProductionAnalysisError("RESULT_SCOPE_INVALID", "Invalid scope.schema_version")
    try:
        normalized_as_of = format_utc_iso(parse_utc_timestamp(scope["as_of"], field_name="result.scope.as_of"))
    except Exception as exc:
        raise ProductionAnalysisError("RESULT_SCOPE_INVALID", f"Invalid scope.as_of: {exc}") from exc
    if scope["as_of"] != normalized_as_of:
        raise ProductionAnalysisError("RESULT_SCOPE_INVALID", "scope.as_of must be normalized UTC ISO-8601")

    if expected_scope is not None and dict(scope) != dict(expected_scope):
        raise ProductionAnalysisError("RESULT_SCOPE_MISMATCH", "result.scope does not match expected task scope")

    snap_sha = root["snapshot_sha256"]
    if not is_sha256_hex(snap_sha):
        raise ProductionAnalysisError("RESULT_SNAPSHOT_SHA_INVALID", "snapshot_sha256 must be 64 lowercase hex chars")
    if expected_snapshot_sha256 is not None and snap_sha != expected_snapshot_sha256:
        raise ProductionAnalysisError("RESULT_SNAPSHOT_SHA_MISMATCH", "snapshot_sha256 does not match task snapshot")

    _check_bounded_text(root["summary"], min_len=1, max_len=600, path="result.summary")

    ev_refs = root["evidence_refs"]
    if not isinstance(ev_refs, list) or len(ev_refs) > 12:
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", "result.evidence_refs must be a list of 0..12 items")
    for idx, item in enumerate(ev_refs):
        _check_evidence_item(item, path=f"result.evidence_refs[{idx}]")

    findings = root["findings"]
    if not isinstance(findings, list) or len(findings) > 12:
        raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", "result.findings must be a list of 0..12 items")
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
            raise ProductionAnalysisError(
                "RESULT_SCHEMA_INVALID",
                f"result.findings[{idx}].evidence_refs must have 1..10 items",
            )
        for r_idx, r_item in enumerate(f_refs):
            _check_evidence_item(r_item, path=f"result.findings[{idx}].evidence_refs[{r_idx}]")

    for section_name in ("risks", "limitations"):
        notes = root[section_name]
        if not isinstance(notes, list) or len(notes) > 12:
            raise ProductionAnalysisError("RESULT_SCHEMA_INVALID", f"result.{section_name} must be a list of 0..12 items")
        for idx, n_item in enumerate(notes):
            n_obj = _check_exact_keys(n_item, {"text", "evidence_refs"}, path=f"result.{section_name}[{idx}]")
            _check_bounded_text(n_obj["text"], min_len=1, max_len=300, path=f"result.{section_name}[{idx}].text")
            n_refs = n_obj["evidence_refs"]
            if not isinstance(n_refs, list) or len(n_refs) > 10:
                raise ProductionAnalysisError(
                    "RESULT_SCHEMA_INVALID",
                    f"result.{section_name}[{idx}].evidence_refs must have 0..10 items",
                )
            for r_idx, r_item in enumerate(n_refs):
                _check_evidence_item(r_item, path=f"result.{section_name}[{idx}].evidence_refs[{r_idx}]")

    if len(findings) == 0 and len(root["limitations"]) == 0:
        raise ProductionAnalysisError(
            "EMPTY_FINDINGS_REQUIRES_LIMITATION",
            "When findings is empty, limitations must include at least one explanation entry",
        )

    reject_forbidden_literals(dict(root), real_account_labels, context="response")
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
        raise ProductionAnalysisError(
            "RESULT_BYTES_OUT_OF_RANGE",
            f"Result file must be 1..{max_bytes} bytes, got {len(raw_bytes) if isinstance(raw_bytes, (bytes, bytearray)) else 'non-bytes'}",
        )
    try:
        parsed = load_strict_json_bytes(bytes(raw_bytes), label="result.json")
    except Exception as exc:
        raise ProductionAnalysisError("RESULT_JSON_INVALID", f"Strict JSON parsing failed: {exc}") from exc
    return validate_result_v1_payload(
        parsed,
        expected_run_id=expected_run_id,
        expected_kind=expected_kind,
        expected_scope=expected_scope,
        expected_snapshot_sha256=expected_snapshot_sha256,
        real_account_labels=real_account_labels,
    )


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
    validate_trial_run_id(run_id)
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
        reject_forbidden_literals({"model": model_id}, real_account_labels, context="cli_metadata")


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
        self.limits.validate()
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
        except ProductionAnalysisError as exc:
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
        "UMask=0007",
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
        f"TemporaryFileSystem=/out/tmp:rw,nosuid,nodev,noexec,mode=0700,uid={config.uid},gid={config.gid},size={config.out_tmpfs_size}",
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
    return _parse_unit_section(unit_text, "Service")


_REQUIRED_PRODUCTION_SERVICE_EXACT: dict[str, str] = {
    "Type": "exec",
    "Slice": "omanalysis.slice",
    "UMask": "0007",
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
    expected_tmpfs_prefix = (
        f"/out/tmp:rw,nosuid,nodev,noexec,mode=0700,uid={expected_uid},gid={expected_gid},size="
    )
    if len(tmpfs_entries) != 1 or not tmpfs_entries[0].startswith(expected_tmpfs_prefix):
        raise ProductionAnalysisError(
            "UNIT_TMPFS_MISMATCH",
            f"TemporaryFileSystem must mount /out/tmp with {expected_tmpfs_prefix}<N>: {tmpfs_entries!r}",
        )
    tmpfs_size_str = tmpfs_entries[0].split("size=", 1)[1]
    try:
        tmpfs_bytes = parse_systemd_bytes(tmpfs_size_str)
    except ProductionAnalysisError as exc:
        raise ProductionAnalysisError("UNIT_TMPFS_MISMATCH", exc.message) from exc
    if tmpfs_bytes < 1024 * 1024 or tmpfs_bytes > 256 * 1024 * 1024:
        raise ProductionAnalysisError("UNIT_TMPFS_MISMATCH", "TemporaryFileSystem size out of bounds (1M..256M)")

    # Resource bounds
    for req_key in ("LimitFSIZE", "MemoryHigh", "MemoryMax", "CPUQuota", "TasksMax"):
        if len(svc.get(req_key, [])) != 1:
            raise ProductionAnalysisError("MISSING_RESOURCE_LIMIT", f"Expected single {req_key} directive")
    mem_high = parse_systemd_bytes(svc["MemoryHigh"][0])
    mem_max = parse_systemd_bytes(svc["MemoryMax"][0])
    parse_systemd_bytes(svc["LimitFSIZE"][0])
    parse_cpu_quota_pct(svc["CPUQuota"][0])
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
    "ALLOWED_LINUX_ARCHES",
    "ALLOWED_RESULT_KINDS",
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
    "SAFE_MODEL_ID_RE",
    "SandboxResourceLimits",
    "SliceResourceLimits",
    "build_production_codex_argv",
    "format_mode_b_unit_name",
    "parse_and_validate_result_v1_bytes",
    "parse_cpu_quota_pct",
    "parse_systemd_bytes",
    "render_om_analysis_slice_unit",
    "render_production_mode_b_service_unit",
    "validate_mode_b_unit_template",
    "validate_production_codex_argv",
    "validate_production_mode_b_service_unit",
    "validate_rendered_slice_unit",
    "validate_result_v1_payload",
    "validate_trial_run_id",
    "verify_pinned_codex_binary_file",
]
