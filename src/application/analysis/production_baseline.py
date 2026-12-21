"""Linux light sandbox, host Codex compatibility probes and analysis result contract."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import stat
import sys
import threading
from typing import Any

from src.application.analysis.contracts import (
    ALLOWED_ACCOUNT_ALIASES,
    ALLOWED_MARKETS,
    AnalysisExportError,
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

ALLOWED_RESULT_KINDS = frozenset({"weekly", "instant"})


PRODUCTION_ENTRY_ENABLED_DEFAULT = True

PINNED_CODEX_CLI_NAME = "codex"

PINNED_CODEX_BASELINE_FLAGS: tuple[str, ...] = (
    '--ephemeral',
    '--ignore-user-config',
    '--json',
    '-c',
    'analytics.enabled=false',
    '-c',
    'check_for_update_on_startup=false',
    '-c',
    'history.persistence="none"',
    '-c',
    'skills.bundled.enabled=false',
    '-c',
    'web_search="disabled"',
    '-c',
    'tools.web_search=false',
    '-c',
    'features.shell_tool=false',
    '-c',
    'features.shell_snapshot=false',
    '-c',
    'features.unified_exec=false',
    '-c',
    'features.multi_agent=false',
    '-c',
    'features.memories=false',
    '-c',
    'approval_policy="never"',
)

PRODUCTION_SANDBOX_UID = 999
PRODUCTION_SANDBOX_GID = 988
PRODUCTION_RUNTIME_MAX_SEC = 175
PRODUCTION_TIMEOUT_STOP_SEC = 5
PRODUCTION_OUT_TMPFS_DEFAULT_SIZE = "16M"
PRODUCTION_DEFAULT_LOOPBACK_PORT = 18443
PRODUCTION_DEFAULT_JOBS_HOST_ROOT = "/var/lib/om-analysis/jobs"
PRODUCTION_MODE_B_UNIT_TEMPLATE_DEFAULT = "om-analysis-modeb@%i.service"
PRODUCTION_SANDBOX_PROXY_DIR = "/var/lib/om-analysis/mnt/proxy"
PRODUCTION_SANDBOX_SOCKET_PATH = PRODUCTION_SANDBOX_PROXY_DIR + "/model.sock"

PRODUCTION_DENIED_SYSCALL_GROUPS: tuple[str, ...] = (
    "~@mount",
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
                "fact_id": {"type": "string", "minLength": 1, "maxLength": 128, "pattern": FACT_ID_RE.pattern},
                "value": {"type": "number"},
                "unit": {"type": "string", "minLength": 1, "maxLength": 32, "pattern": UNIT_RE.pattern},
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


_RESULT_ROOT_KEYS = frozenset(ANALYSIS_RESULT_V1_SCHEMA["required"])
_RESULT_SCHEMA_KEYS = _RESULT_ROOT_KEYS | frozenset({
    "account_alias", "market", "as_of", "fact_id", "value", "unit", "topic", "interpretation", "text",
})
_RESULT_SECTIONS = ("evidence_refs", "findings", "risks", "limitations")
_RESULT_DIAG_STAGES = frozenset({
    "bytes_range", "utf8", "json_decode", "schema_validation", "identity_check", "policy_check", "proxy_hash",
})
_RESULT_DIAG_SUB_CODES = frozenset({
    "BYTES_OUT_OF_RANGE", "INVALID_UTF8", "EMPTY_TEXT", "JSON_DECODE_ERROR", "JSON_DUPLICATE_KEY",
    "JSON_NON_FINITE", "NOT_OBJECT", "MISSING_KEYS", "EXTRA_KEYS", "NOT_STRING", "LENGTH_OUT_OF_RANGE",
    "NOT_LIST", "LIST_TOO_LONG", "FINDING_EVIDENCE_EMPTY", "EVIDENCE_FACT_ID_NOT_STRING",
    "EVIDENCE_FACT_ID_PATTERN_INVALID", "EVIDENCE_VALUE_NOT_NUMBER", "EVIDENCE_VALUE_NON_FINITE",
    "EVIDENCE_UNIT_NOT_STRING", "EVIDENCE_UNIT_PATTERN_INVALID", "SCHEMA_VERSION_MISMATCH",
    "RUN_ID_INVALID", "RUN_ID_MISMATCH", "KIND_INVALID", "KIND_MISMATCH", "SCOPE_FIELD_INVALID",
    "SCOPE_AS_OF_INVALID", "SCOPE_AS_OF_NOT_NORMALIZED", "SCOPE_MISMATCH", "SNAPSHOT_SHA_INVALID",
    "SNAPSHOT_SHA_MISMATCH", "EMPTY_FINDINGS_WITHOUT_LIMITATION", "FORBIDDEN_LITERAL", "PROXY_HASH_MISMATCH",
})
_RESULT_DIAG_CODES = frozenset({
    "RESULT_BYTES_OUT_OF_RANGE", "RESULT_JSON_INVALID", "RESULT_SCHEMA_INVALID", "RESULT_SCHEMA_EXTRA_KEYS",
    "RESULT_SCHEMA_MISSING_KEYS", "RESULT_SCHEMA_LENGTH_INVALID", "RESULT_SCHEMA_VERSION_MISMATCH",
    "INVALID_TRIAL_RUN_ID", "RESULT_RUN_ID_MISMATCH", "RESULT_KIND_INVALID", "RESULT_KIND_MISMATCH",
    "RESULT_SCOPE_INVALID", "RESULT_SCOPE_MISMATCH", "RESULT_SNAPSHOT_SHA_INVALID", "RESULT_SNAPSHOT_SHA_MISMATCH",
    "EMPTY_FINDINGS_REQUIRES_LIMITATION", "EGRESS_FORBIDDEN_LITERAL", "ADAPTER_UNVERIFIED_PROXY_EXCHANGE",
})
_RESULT_DIAG_PATHS = frozenset(
    {"result"} | {"result." + key for key in _RESULT_ROOT_KEYS}
    | {"result.scope." + key for key in ("account_alias", "market", "as_of", "schema_version")}
    | {"result.evidence_refs[]" + suffix for suffix in ("", ".fact_id", ".value", ".unit")}
    | {"result." + section + "[]" + suffix
       for section in ("findings", "risks", "limitations")
       for suffix in (("", ".topic", ".interpretation", ".evidence_refs") if section == "findings"
                      else ("", ".text", ".evidence_refs"))}
    | {"result." + section + "[].evidence_refs[]" + suffix
       for section in ("findings", "risks", "limitations") for suffix in ("", ".fact_id", ".value", ".unit")}
)
_RESULT_JSON_TYPES = frozenset({"object", "array", "string", "number", "bool", "null", "unparsed"})


def _result_json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float, Decimal)):
        return "number"
    return "unparsed"


def _sanitize_result_diag(raw_diag: Any) -> dict[str, Any] | None:
    """Copy only enumerated structure and nonnegative integer counts; never model text."""
    if not isinstance(raw_diag, dict):
        return None
    safe: dict[str, Any] = {}
    enums = {"parse_stage": _RESULT_DIAG_STAGES, "error_code": _RESULT_DIAG_CODES,
             "sub_code": _RESULT_DIAG_SUB_CODES, "error_path": _RESULT_DIAG_PATHS,
             "root_json_type": _RESULT_JSON_TYPES, "actual_type": _RESULT_JSON_TYPES}
    for key, allowed in enums.items():
        value = raw_diag.get(key)
        if isinstance(value, str) and value in allowed:
            safe[key] = value
    for key in ("raw_result_bytes", "item_index", "ref_index", "extra_key_count", "object_extra_key_count", "actual_len"):
        value = raw_diag.get(key)
        if type(value) is int and value >= 0:
            safe[key] = value
    if type(raw_diag.get("has_markdown_fence")) is bool:
        safe["has_markdown_fence"] = raw_diag["has_markdown_fence"]
    for key, allowed in (("top_level_known_keys", _RESULT_ROOT_KEYS), ("missing_required_keys", _RESULT_ROOT_KEYS),
                         ("object_missing_required_keys", _RESULT_SCHEMA_KEYS)):
        value = raw_diag.get(key)
        if isinstance(value, list):
            safe[key] = sorted({v for v in value if isinstance(v, str) and v in allowed})
    counts = raw_diag.get("section_counts")
    if isinstance(counts, dict):
        safe["section_counts"] = {key: counts[key] for key in _RESULT_SECTIONS
                                  if type(counts.get(key)) is int and counts[key] >= 0}
    return safe or None


def _result_structure(payload: Any) -> dict[str, Any]:
    diag: dict[str, Any] = {"root_json_type": _result_json_type(payload)}
    if isinstance(payload, Mapping):
        keys = set(payload)
        diag.update(top_level_known_keys=sorted(keys & _RESULT_ROOT_KEYS),
                    missing_required_keys=sorted(_RESULT_ROOT_KEYS - keys),
                    extra_key_count=len(keys - _RESULT_ROOT_KEYS),
                    section_counts={key: len(payload[key]) for key in _RESULT_SECTIONS
                                    if isinstance(payload.get(key), list)})
    return diag


_RESULT_VALUE_UNSET = object()


def _result_error(code: str, sub_code: str, path: str, value: Any = _RESULT_VALUE_UNSET,
                  *, stage: str = "schema_validation", **counts: Any) -> ProductionAnalysisError:
    indices = [int(index) for index in re.findall(r"\[(\d+)\]", path)]
    diag = dict(parse_stage=stage, error_code=code, sub_code=sub_code,
                error_path=re.sub(r"\[\d+\]", "[]", path), **counts)
    if value is not _RESULT_VALUE_UNSET:
        diag["actual_type"] = _result_json_type(value)
    if isinstance(value, (str, list, Mapping)):
        diag["actual_len"] = len(value)
    if indices:
        diag["item_index"] = indices[0]
    if len(indices) > 1:
        diag["ref_index"] = indices[1]
    return ProductionAnalysisError(code, sub_code, details={"result_diag": _sanitize_result_diag(diag)})


def _check_exact_keys(obj: Any, required: set[str], *, path: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise _result_error("RESULT_SCHEMA_INVALID", "NOT_OBJECT", path, obj)
    keys = set(obj.keys())
    extra = keys - required
    missing = required - keys
    if extra:
        # Root snapshot counts and nested object counts have distinct audit fields.
        field = "extra_key_count" if path == "result" else "object_extra_key_count"
        raise _result_error("RESULT_SCHEMA_EXTRA_KEYS", "EXTRA_KEYS", path, obj, **{field: len(extra)})
    if missing:
        field = "missing_required_keys" if path == "result" else "object_missing_required_keys"
        raise _result_error("RESULT_SCHEMA_MISSING_KEYS", "MISSING_KEYS", path, obj, **{field: sorted(missing)})
    return obj


def _check_bounded_text(value: Any, *, min_len: int, max_len: int, path: str) -> str:
    if not isinstance(value, str):
        raise _result_error("RESULT_SCHEMA_INVALID", "NOT_STRING", path, value)
    if len(value.strip()) < min_len or len(value) > max_len:
        raise _result_error("RESULT_SCHEMA_LENGTH_INVALID", "LENGTH_OUT_OF_RANGE", path, value)
    return value


def _check_evidence_item(item: Any, *, path: str) -> None:
    obj = _check_exact_keys(item, {"fact_id", "value", "unit"}, path=path)
    fact_id = obj["fact_id"]
    if not isinstance(fact_id, str) or not FACT_ID_RE.fullmatch(fact_id):
        raise _result_error("RESULT_SCHEMA_INVALID", "EVIDENCE_FACT_ID_PATTERN_INVALID"
                            if isinstance(fact_id, str) else "EVIDENCE_FACT_ID_NOT_STRING", path + ".fact_id", fact_id)
    val = obj["value"]
    if isinstance(val, bool) or not isinstance(val, (int, float, Decimal)):
        raise _result_error("RESULT_SCHEMA_INVALID", "EVIDENCE_VALUE_NOT_NUMBER", path + ".value", val)
    if isinstance(val, float) and not math.isfinite(val):
        raise _result_error("RESULT_SCHEMA_INVALID", "EVIDENCE_VALUE_NON_FINITE", path + ".value", val)
    try:
        dec = Decimal(str(val))
    except InvalidOperation as exc:
        raise _result_error("RESULT_SCHEMA_INVALID", "EVIDENCE_VALUE_NON_FINITE", path + ".value", val) from exc
    if not dec.is_finite():
        raise _result_error("RESULT_SCHEMA_INVALID", "EVIDENCE_VALUE_NON_FINITE", path + ".value", val)
    unit = obj["unit"]
    if not isinstance(unit, str) or not UNIT_RE.fullmatch(unit):
        raise _result_error("RESULT_SCHEMA_INVALID", "EVIDENCE_UNIT_PATTERN_INVALID"
                            if isinstance(unit, str) else "EVIDENCE_UNIT_NOT_STRING", path + ".unit", unit)


def _validate_result_v1_payload(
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
        raise _result_error("RESULT_SCHEMA_VERSION_MISMATCH", "SCHEMA_VERSION_MISMATCH", "result.schema_version", root["schema_version"], stage="identity_check")
    run_id = root["run_id"]
    if not isinstance(run_id, str) or not RUN_ID_32HEX_RE.fullmatch(run_id):
        raise _result_error("INVALID_TRIAL_RUN_ID", "RUN_ID_INVALID", "result.run_id", run_id, stage="identity_check")
    if expected_run_id is not None and run_id != expected_run_id:
        raise _result_error("RESULT_RUN_ID_MISMATCH", "RUN_ID_MISMATCH", "result.run_id", run_id, stage="identity_check")

    kind = root["kind"]
    if not isinstance(kind, str) or kind not in ALLOWED_RESULT_KINDS:
        raise _result_error("RESULT_KIND_INVALID", "KIND_INVALID", "result.kind", kind, stage="identity_check")
    if expected_kind is not None and kind != expected_kind:
        raise _result_error("RESULT_KIND_MISMATCH", "KIND_MISMATCH", "result.kind", kind, stage="identity_check")

    scope = _check_exact_keys(
        root["scope"],
        {"account_alias", "market", "as_of", "schema_version"},
        path="result.scope",
    )
    if not isinstance(scope["account_alias"], str) or scope["account_alias"] not in ALLOWED_ACCOUNT_ALIASES:
        raise _result_error("RESULT_SCOPE_INVALID", "SCOPE_FIELD_INVALID", "result.scope.account_alias", scope["account_alias"], stage="identity_check")
    if not isinstance(scope["market"], str) or scope["market"] not in ALLOWED_MARKETS:
        raise _result_error("RESULT_SCOPE_INVALID", "SCOPE_FIELD_INVALID", "result.scope.market", scope["market"], stage="identity_check")
    if scope["schema_version"] != SNAPSHOT_SCHEMA_VERSION:
        raise _result_error("RESULT_SCOPE_INVALID", "SCOPE_FIELD_INVALID", "result.scope.schema_version", scope["schema_version"], stage="identity_check")
    try:
        normalized_as_of = format_utc_iso(parse_utc_timestamp(scope["as_of"], field_name="result.scope.as_of"))
    except Exception as exc:
        raise _result_error("RESULT_SCOPE_INVALID", "SCOPE_AS_OF_INVALID", "result.scope.as_of", scope["as_of"], stage="identity_check") from exc
    if scope["as_of"] != normalized_as_of:
        raise _result_error("RESULT_SCOPE_INVALID", "SCOPE_AS_OF_NOT_NORMALIZED", "result.scope.as_of", scope["as_of"], stage="identity_check")

    if expected_scope is not None and dict(scope) != dict(expected_scope):
        raise _result_error("RESULT_SCOPE_MISMATCH", "SCOPE_MISMATCH", "result.scope", scope, stage="identity_check")

    snap_sha = root["snapshot_sha256"]
    if not is_sha256_hex(snap_sha):
        raise _result_error("RESULT_SNAPSHOT_SHA_INVALID", "SNAPSHOT_SHA_INVALID", "result.snapshot_sha256", snap_sha, stage="identity_check")
    if expected_snapshot_sha256 is not None and snap_sha != expected_snapshot_sha256:
        raise _result_error("RESULT_SNAPSHOT_SHA_MISMATCH", "SNAPSHOT_SHA_MISMATCH", "result.snapshot_sha256", snap_sha, stage="identity_check")

    _check_bounded_text(root["summary"], min_len=1, max_len=600, path="result.summary")

    ev_refs = root["evidence_refs"]
    if not isinstance(ev_refs, list) or len(ev_refs) > 12:
        raise _result_error("RESULT_SCHEMA_INVALID", "NOT_LIST" if not isinstance(ev_refs, list)
                                else "LIST_TOO_LONG", "result.evidence_refs", ev_refs)
    for idx, item in enumerate(ev_refs):
        _check_evidence_item(item, path=f"result.evidence_refs[{idx}]")

    findings = root["findings"]
    if not isinstance(findings, list) or len(findings) > 12:
        raise _result_error("RESULT_SCHEMA_INVALID", "NOT_LIST" if not isinstance(findings, list)
                                else "LIST_TOO_LONG", "result.findings", findings)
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
            raise _result_error("RESULT_SCHEMA_INVALID", "NOT_LIST" if not isinstance(f_refs, list)
                                else "FINDING_EVIDENCE_EMPTY" if not f_refs else "LIST_TOO_LONG",
                                f"result.findings[{idx}].evidence_refs", f_refs)
        for r_idx, r_item in enumerate(f_refs):
            _check_evidence_item(r_item, path=f"result.findings[{idx}].evidence_refs[{r_idx}]")

    for section_name in ("risks", "limitations"):
        notes = root[section_name]
        if not isinstance(notes, list) or len(notes) > 12:
            raise _result_error("RESULT_SCHEMA_INVALID", "NOT_LIST" if not isinstance(notes, list)
                                else "LIST_TOO_LONG", f"result.{section_name}", notes)
        for idx, n_item in enumerate(notes):
            n_obj = _check_exact_keys(n_item, {"text", "evidence_refs"}, path=f"result.{section_name}[{idx}]")
            _check_bounded_text(n_obj["text"], min_len=1, max_len=300, path=f"result.{section_name}[{idx}].text")
            n_refs = n_obj["evidence_refs"]
            if not isinstance(n_refs, list) or len(n_refs) > 10:
                raise _result_error("RESULT_SCHEMA_INVALID", "NOT_LIST" if not isinstance(n_refs, list)
                                    else "LIST_TOO_LONG", f"result.{section_name}[{idx}].evidence_refs", n_refs)
            for r_idx, r_item in enumerate(n_refs):
                _check_evidence_item(r_item, path=f"result.{section_name}[{idx}].evidence_refs[{r_idx}]")

    if len(findings) == 0 and len(root["limitations"]) == 0:
        raise _result_error("EMPTY_FINDINGS_REQUIRES_LIMITATION", "EMPTY_FINDINGS_WITHOUT_LIMITATION",
                            "result.limitations", stage="policy_check")

    try:
        reject_forbidden_literals(dict(root), real_account_labels, context="response")
    except AnalysisExportError as exc:
        raise _result_error("EGRESS_FORBIDDEN_LITERAL", "FORBIDDEN_LITERAL", "result", stage="policy_check") from exc
    return dict(root)


def validate_result_v1_payload(
    payload: Any,
    *,
    expected_run_id: str | None = None,
    expected_kind: str | None = None,
    expected_scope: Mapping[str, Any] | None = None,
    expected_snapshot_sha256: str | None = None,
    real_account_labels: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate and attach only safe structural context to every result failure."""
    try:
        return _validate_result_v1_payload(
            payload, expected_run_id=expected_run_id, expected_kind=expected_kind,
            expected_scope=expected_scope, expected_snapshot_sha256=expected_snapshot_sha256,
            real_account_labels=real_account_labels,
        )
    except ProductionAnalysisError as exc:
        diag = {"raw_result_bytes": 0, "has_markdown_fence": False, **_result_structure(payload),
                **exc.details["result_diag"]}
        exc.details = {"result_diag": _sanitize_result_diag(diag)}
        raise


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
    """Parse strict UTF-8 JSON and retain only enumerated failure diagnostics."""
    is_bytes = isinstance(raw_bytes, (bytes, bytearray))
    context = {"raw_result_bytes": len(raw_bytes) if is_bytes else 0,
               "has_markdown_fence": is_bytes and b"```" in raw_bytes[:256], "root_json_type": "unparsed"}
    try:
        if not is_bytes or not (1 <= len(raw_bytes) <= max_bytes):
            raise _result_error("RESULT_BYTES_OUT_OF_RANGE", "BYTES_OUT_OF_RANGE", "result", stage="bytes_range")
        try:
            parsed = load_strict_json_bytes(bytes(raw_bytes), label="result.json")
        except Exception as exc:
            sub = {"INVALID_UTF8": "INVALID_UTF8", "DUPLICATE_JSON_KEY": "JSON_DUPLICATE_KEY",
                   "NON_FINITE_JSON_NUMBER": "JSON_NON_FINITE"}.get(getattr(exc, "code", None), "JSON_DECODE_ERROR")
            if not raw_bytes.strip():
                sub = "EMPTY_TEXT"
            raise _result_error("RESULT_JSON_INVALID", sub, "result",
                                stage="utf8" if sub == "INVALID_UTF8" else "json_decode") from exc
        context.update(_result_structure(parsed))
        return validate_result_v1_payload(
            parsed, expected_run_id=expected_run_id, expected_kind=expected_kind,
            expected_scope=expected_scope, expected_snapshot_sha256=expected_snapshot_sha256,
            real_account_labels=real_account_labels,
        )
    except ProductionAnalysisError as exc:
        exc.details = {"result_diag": _sanitize_result_diag({**context, **exc.details["result_diag"],
                                                          "raw_result_bytes": context["raw_result_bytes"],
                                                          "has_markdown_fence": context["has_markdown_fence"]})}
        raise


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
    if UNRESOLVED_PLACEHOLDER_RE.search(clean):
        raise ProductionAnalysisError("INVALID_ENTRYPOINT_PATH", f"{label} contains unresolved placeholders")
    if clean == "/":
        raise ProductionAnalysisError("INVALID_ENTRYPOINT_PATH", f"{label} must point to a file inside the read-only root")
    if not all(
        ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "._/-@"
        for ch in clean
    ):
        raise ProductionAnalysisError("INVALID_ENTRYPOINT_PATH", f"{label} contains disallowed path characters")
    for prefix in _FORBIDDEN_ENTRYPOINT_PREFIXES:
        if clean == prefix or clean.startswith(f"{prefix}/"):
            raise ProductionAnalysisError(
                "INVALID_ENTRYPOINT_PATH",
                f"{label} must reside inside the read-only host paths, not under {prefix}",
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


_CODEX_COMPAT_CACHE: set[tuple[str, int, int, int, int]] = set()
_CODEX_COMPAT_LOCK = threading.Lock()
_CODEX_REQUIRED_FLAGS = (
    "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
    "--output-schema", "--output-last-message", "--sandbox",
)


def resolve_host_codex_binary(path: str | None = None) -> str:
    """Discover and locally probe Codex once per file identity/metadata; never run a task."""
    candidate = path if path is not None else (os.environ.get("OM_ANALYSIS_CODEX_BIN", "").strip() or shutil.which("codex") or "/usr/local/bin/codex")
    _validate_restricted_entrypoint_path(candidate, label="codex_bin")
    candidate_path = Path(candidate)
    if candidate_path.is_symlink():
        target = candidate_path.readlink()
        if target.is_absolute():
            _validate_restricted_entrypoint_path(str(target), label="codex_bin")
    binary = candidate_path.resolve()
    # Linux npm distributions keep the native executable alongside the JS wrapper.
    if binary.suffix == ".js":
        import platform
        triple = {"x86_64": "x86_64-unknown-linux-musl", "aarch64": "aarch64-unknown-linux-musl"}.get(platform.machine())
        if triple:
            package = binary.parent.parent
            platform_package = "codex-linux-x64" if platform.machine() == "x86_64" else "codex-linux-arm64"
            for root in (
                package,
                package / "node_modules" / "@openai" / platform_package,
                package.parent / platform_package,
                package.parent.parent / "@openai" / platform_package,
            ):
                for relative in ("bin/codex", "codex/codex"):
                    native = root / "vendor" / triple / relative
                    if native.is_file():
                        binary = native.resolve()
                        break
                if binary != Path(candidate).resolve():
                    break
    clean = _validate_restricted_entrypoint_path(str(binary), label="codex_bin")
    try:
        info = binary.stat()
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise OSError("not executable")
        if sys.platform == "linux":
            required = (stat.S_IRUSR | stat.S_IXUSR) if info.st_uid == 999 else (
                (stat.S_IRGRP | stat.S_IXGRP) if info.st_gid == 988 else (stat.S_IROTH | stat.S_IXOTH))
            if info.st_mode & required != required:
                raise OSError("Codex is not readable/executable by the sandbox identity")
        key = (clean, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        with _CODEX_COMPAT_LOCK:
            if key not in _CODEX_COMPAT_CACHE:
                env = {"PATH": "/usr/local/bin:/usr/bin:/bin"}
                version = subprocess.run([clean, "--version"], capture_output=True, timeout=10, env=env, check=True)
                help_result = subprocess.run([clean, "exec", "--help"], capture_output=True, timeout=10, env=env, check=True)
                help_text = help_result.stdout.decode("utf-8", errors="replace")
                if not version.stdout.startswith(b"codex-cli ") or any(flag not in help_text.split() for flag in _CODEX_REQUIRED_FLAGS):
                    raise ValueError("incompatible CLI")
                _CODEX_COMPAT_CACHE.add(key)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ProductionAnalysisError("CODEX_COMPATIBILITY_FAILED", "Host Codex is unavailable or incompatible") from exc
    return clean


def build_production_codex_argv(
    *,
    codex_bin: str = "/usr/local/bin/codex",
    schema_path: str = "/var/lib/om-analysis/mnt/input/result.schema.json",
    output_path: str = "/var/lib/om-analysis/mnt/out/result.json",
    model_id: str | None = None,
) -> tuple[str, ...]:
    """Build the verified 1b-0 Codex non-interactive read-only stdin-only argv."""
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
    expected_codex_bin: str = "/usr/local/bin/codex",
    expected_schema_path: str = "/var/lib/om-analysis/mnt/input/result.schema.json",
    expected_output_path: str = "/var/lib/om-analysis/mnt/out/result.json",
    real_account_labels: Sequence[str] = (),
) -> None:
    """Strictly verify Codex argv matches the 1b-0 real-machine verified baseline."""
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
        raise ProductionAnalysisError("INVALID_CLI_ARGV", "CLI argv length does not match verified Codex baseline")
    if any(not isinstance(item, str) or not item for item in argv):
        raise ProductionAnalysisError("INVALID_CLI_ARGV", "CLI argv items must be non-empty strings")
    for token in argv:
        flag = token.split("=", 1)[0]
        if flag in _FORBIDDEN_CLI_FLAGS:
            raise ProductionAnalysisError("FORBIDDEN_CLI_FLAG", f"Forbidden CLI flag in argv: {flag}")
    if list(argv[: len(expected_prefix)]) != expected_prefix:
        raise ProductionAnalysisError(
            "INVALID_CLI_ARGV",
            "CLI argv does not match verified Codex ephemeral/no-user-config/no-history/no-bundled-skills baseline",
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
    """Linux host-binary light sandbox configuration."""

    limits: SandboxResourceLimits
    loopback_port: int = PRODUCTION_DEFAULT_LOOPBACK_PORT
    uid: int = PRODUCTION_SANDBOX_UID
    gid: int = PRODUCTION_SANDBOX_GID
    jobs_host_root: str = PRODUCTION_DEFAULT_JOBS_HOST_ROOT
    proxy_socket_host_root: str | None = None
    python_bin: str = "/usr/bin/python3"
    worker_entry_path: str = "/opt/options-monitor/current/src/application/analysis/worker_entry.py"
    resolv_conf_path: str = "/var/lib/om-analysis/resolv.conf"
    mount_root: str = "/var/lib/om-analysis/mnt"
    scratch_tmpfs_size: str = "64M"
    unit_template: str = PRODUCTION_MODE_B_UNIT_TEMPLATE_DEFAULT

    def validate(self) -> None:
        self.limits.validate()
        if self.uid != 999 or self.gid != 988:
            raise ProductionAnalysisError("INVALID_SANDBOX_IDENTITY", "Sandbox requires uid 999 and gid 988")
        if isinstance(self.loopback_port, bool) or not isinstance(self.loopback_port, int) or not 18440 <= self.loopback_port <= 18447:
            raise ProductionAnalysisError("INVALID_LOOPBACK_PORT", "Bridge port must be in 18440..18447")
        for label in ("python_bin", "worker_entry_path"):
            _validate_restricted_entrypoint_path(getattr(self, label), label=label)
        for label in ("jobs_host_root", "mount_root", "resolv_conf_path", "proxy_socket_host_root"):
            value = getattr(self, label)
            if value is not None:
                clean = _validate_clean_abs_path(value, label=label)
                if not any(clean.startswith(prefix) for prefix in _ALLOWED_HOST_ROOT_PREFIXES) or "%" in clean or ":" in clean:
                    raise ProductionAnalysisError("INVALID_PATH", f"Invalid {label}")
        if not 1024**2 <= parse_systemd_bytes(self.scratch_tmpfs_size) <= 256 * 1024**2:
            raise ProductionAnalysisError("INVALID_OUT_TMPFS_SIZE", "Scratch must be 1M..256M")
        validate_mode_b_unit_template(self.unit_template)


_PRIVATE_NETWORKS = "10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 0.0.0.0/8 224.0.0.0/4 240.0.0.0/4"
_SENSITIVE_PATHS = "/var/lib/options-monitor /etc/options-monitor /etc/credstore.encrypted /run/options-monitor /etc/sudoers /etc/sudoers.d"


def render_production_mode_b_service_unit(config: ProductionModeBUnitConfig) -> str:
    """Render the Linux light sandbox, retaining the existing adapter callback contract."""
    config.validate()
    m = config.mount_root
    proxy = config.proxy_socket_host_root or config.jobs_host_root
    hidden_roots = [config.jobs_host_root]
    if proxy != config.jobs_host_root and not Path(proxy).is_relative_to(config.jobs_host_root):
        hidden_roots.append(proxy)
    values = {
        "Type": "exec", "Slice": "omanalysis.slice", "User": str(config.uid), "Group": str(config.gid),
        "UMask": "0007", "WorkingDirectory": f"{m}/scratch",
        "NoNewPrivileges": "yes", "CapabilityBoundingSet": "", "AmbientCapabilities": "",
        "RestrictNamespaces": "yes", "RestrictSUIDSGID": "yes", "LockPersonality": "yes",
        "PrivateTmp": "yes", "PrivateDevices": "yes", "PrivateIPC": "yes",
        "ProtectSystem": "strict", "ProtectHome": "yes", "ProtectProc": "invisible", "ProcSubset": "pid",
        "ProtectKernelTunables": "yes", "ProtectKernelModules": "yes", "ProtectControlGroups": "yes",
        "InaccessiblePaths": " ".join([*("-" + p for p in _SENSITIVE_PATHS.split()), *hidden_roots]),
        "SystemCallArchitectures": "native", "SystemCallFilter": PRODUCTION_SYSCALL_DENY_SPEC,
        "RestrictAddressFamilies": PRODUCTION_MODE_B_ADDRESS_FAMILIES,
        "IPAddressDeny": _PRIVATE_NETWORKS + " ::/0", "SocketBindDeny": "any", "SocketBindAllow": "ipv4:tcp:18440-18447",
        "TemporaryFileSystem": f"{m}/scratch:rw,nosuid,nodev,mode=0700,uid=999,gid=988,size={config.scratch_tmpfs_size}",
        "ReadWritePaths": f"{m}/out",
        "Environment": f"HOME={m}/scratch/home CODEX_HOME={m}/scratch/codex CODEX_SQLITE_HOME={m}/scratch/codex TMPDIR={m}/scratch/tmp PATH=/usr/local/bin:/usr/bin:/bin",
        "ExecStart": f"{config.python_bin} -I -B {config.worker_entry_path} --input-dir {m}/input --out-dir {m}/out --scratch-dir {m}/scratch --socket {m}/proxy/model.sock --loopback-port {config.loopback_port}",
        "StandardInput": "null", "StandardOutput": "null", "StandardError": "null", "LimitCORE": "0",
        "LimitFSIZE": config.limits.file_max, "MemoryHigh": config.limits.memory_high, "MemoryMax": config.limits.memory_max,
        "MemorySwapMax": "0", "CPUQuota": config.limits.cpu_quota, "TasksMax": str(config.limits.tasks_max),
        "RuntimeMaxSec": "175s", "TimeoutStopSec": "5s", "KillMode": "control-group", "KillSignal": "SIGTERM",
        "SendSIGKILL": "yes", "FinalKillSignal": "SIGKILL", "Restart": "no",
    }
    lines = ["[Unit]", "Description=Options Monitor light analysis sandbox (%i)", "PartOf=omanalysis.slice", "", "[Service]"]
    lines += [f"{k}={v}" for k, v in values.items()]
    lines += ["SocketBindAllow=ipv4:udp"]
    lines += [f"BindReadOnlyPaths={config.jobs_host_root}/%i/input:{m}/input", f"BindReadOnlyPaths={config.resolv_conf_path}:/etc/resolv.conf",
              f"BindPaths={config.jobs_host_root}/%i/out:{m}/out", f"BindPaths={proxy}/%i/proxy:{m}/proxy:norbind"]
    return "\n".join(lines) + "\n"


def validate_production_mode_b_service_unit(
    unit_text: str, *, expected_uid: int = 999, expected_gid: int = 988,
    expected_loopback_port: int | None = None,
    expected_jobs_host_root: str = PRODUCTION_DEFAULT_JOBS_HOST_ROOT,
    expected_proxy_socket_host_root: str | None = None,
    config: ProductionModeBUnitConfig | None = None,
) -> dict[str, list[str]]:
    """Reject any deviation from the explicitly configured thin sandbox contract."""
    if not isinstance(unit_text, str) or not unit_text.strip():
        raise ProductionAnalysisError("EMPTY_UNIT_TEXT", "Systemd unit text is empty")
    sections = [line.strip()[1:-1] for line in unit_text.splitlines()
                if line.strip().startswith("[") and line.strip().endswith("]")]
    if sections != ["Unit", "Service"]:
        raise ProductionAnalysisError("UNIT_HARDENING_MISMATCH", "Only one Unit and one Service section are allowed")
    unit = _parse_unit_section(unit_text, "Unit")
    svc = _parse_unit_section(unit_text, "Service")
    if expected_loopback_port is not None and (isinstance(expected_loopback_port, bool)
            or not isinstance(expected_loopback_port, int) or not 18440 <= expected_loopback_port <= 18447):
        raise ProductionAnalysisError("INVALID_LOOPBACK_PORT", "Expected bridge port must be in 18440..18447")
    for key in _FORBIDDEN_UNIT_DIRECTIVES | {"RootImage", "RootImageOptions", "RootDirectory", "PrivateNetwork", "IPAddressAllow"}:
        if key in svc:
            raise ProductionAnalysisError("FORBIDDEN_UNIT_DIRECTIVE", f"Forbidden {key}")
    if any("io_uring_*" in v for v in svc.get("SystemCallFilter", [])):
        raise ProductionAnalysisError("UNIT_SYSCALL_WILDCARD_FORBIDDEN", "List io_uring syscalls explicitly")
    tasks_values = svc.get("TasksMax", [])
    if len(tasks_values) != 1 or not re.fullmatch(r"[1-9][0-9]*", tasks_values[0]):
        raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", "TasksMax must be a positive decimal integer")
    try:
        tasks_max = int(tasks_values[0])
    except ValueError as exc:
        raise ProductionAnalysisError("INVALID_RESOURCE_LIMIT", "TasksMax is out of range") from exc
    if config is None:
        config = ProductionModeBUnitConfig(
            limits=SandboxResourceLimits(file_max=svc.get("LimitFSIZE", [""])[0], memory_high=svc.get("MemoryHigh", [""])[0],
                memory_max=svc.get("MemoryMax", [""])[0], cpu_quota=svc.get("CPUQuota", [""])[0], tasks_max=tasks_max),
            uid=expected_uid, gid=expected_gid, loopback_port=PRODUCTION_DEFAULT_LOOPBACK_PORT if expected_loopback_port is None else expected_loopback_port,
            jobs_host_root=expected_jobs_host_root, proxy_socket_host_root=expected_proxy_socket_host_root,
        )
    rendered = render_production_mode_b_service_unit(config)
    expected = _parse_unit_section(rendered, "Service")
    if svc != expected or unit != _parse_unit_section(rendered, "Unit"):
        raise ProductionAnalysisError("UNIT_HARDENING_MISMATCH", "Unit differs from configured Linux sandbox contract")
    return svc


def render_linux_egress_nftables() -> str:
    """Render the fixed UID-scoped egress rules (installation is an operator action)."""
    denied = ", ".join(("127.0.0.0/8", *_PRIVATE_NETWORKS.split()))
    return ("add table inet om_analysis_egress\ndelete table inet om_analysis_egress\n"
            "table inet om_analysis_egress {\n    chain output {\n"
            "        type filter hook output priority 0; policy accept;\n"
            "        meta skuid 999 jump uid999_egress\n    }\n    chain uid999_egress {\n"
            "        meta nfproto ipv6 counter drop\n        ct state established,related accept\n"
            "        ip daddr 127.0.0.1 tcp dport 18440-18447 accept\n"
            f"        ip daddr {{ {denied} }} counter drop\n"
            "        meta l4proto { udp, tcp } th dport 53 accept\n"
            "        tcp dport { 80, 443 } accept\n        counter drop\n    }\n}\n")


def validate_linux_egress_nftables(text: str) -> None:
    """Fail closed on changed rule order, identity or destinations."""
    if text != render_linux_egress_nftables():
        raise ProductionAnalysisError("INVALID_EGRESS_RULES", "Egress rules differ from approved template")


__all__ = [
    "ALLOWED_RESULT_KINDS",
    "ANALYSIS_RESULT_SCHEMA_VERSION",
    "ANALYSIS_RESULT_V1_SCHEMA",
    "DUMMY_API_KEY_PLACEHOLDER",
    "PINNED_CODEX_BASELINE_FLAGS",
    "PINNED_CODEX_CLI_NAME",
    "PRODUCTION_ALLOWED_NETWORK_SYSCALLS",
    "PRODUCTION_DEFAULT_JOBS_HOST_ROOT",
    "PRODUCTION_DEFAULT_LOOPBACK_PORT",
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
    "resolve_host_codex_binary",
    "render_linux_egress_nftables",
    "validate_linux_egress_nftables",
]
