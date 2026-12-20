"""Shared contracts, strict JSON parsing, and UTC normalization for analysis export."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any


SNAPSHOT_SCHEMA_VERSION = "om.analysis.snapshot.v1"
FACT_TABLE_SCHEMA_VERSION = "om.analysis.fact_table.v1"
EXPORT_BUNDLE_SCHEMA_VERSION = "om.analysis.export_bundle.v1"
EXPORTER_RULE_VERSION = "om.analysis.weekly_exporter.v1"

ALLOWED_ACCOUNT_ALIASES = frozenset({"account_a", "account_b"})
ALLOWED_MARKETS = frozenset({"HK", "US"})
MARKET_CURRENCY = {"HK": "HKD", "US": "USD"}
ALLOWED_CONFIG_SOURCES = frozenset({"runtime", "local_user"})
ALLOWED_STRATEGY_MODES = frozenset({"put", "call"})
ALLOWED_BOUNDARY_PATHS = (
    "sell_put.max_strike",
    "sell_put.min_strike",
    "sell_call.min_strike",
    "sell_call.max_strike",
)
ALLOWED_BOUNDARY_PATH_SET = frozenset(ALLOWED_BOUNDARY_PATHS)

ACCOUNT_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RUN_ID_RE = re.compile(r"^[0-9A-Za-z._-]+$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

GAP_CODES = frozenset(
    {
        "account_snapshot_error",
        "candidate_evidence_unavailable",
        "candidate_fetch_failed",
        "coverage_partial",
        "coverage_unavailable",
        "direction_capability_unavailable",
        "global_evidence_error",
        "legacy_hard_strike_present",
        "no_candidate_snapshots",
        "partial_universe",
        "price_after_cutoff",
        "price_missing",
        "price_stale",
        "price_timestamp_missing",
        "unknown_reject_reason",
    }
)


class AnalysisExportError(ValueError):
    """Fail-closed domain error raised whenever Stage 1a verification or export rejects an input."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})


def is_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA256_HEX_RE.fullmatch(value))


def is_valid_account_label(value: Any) -> bool:
    return isinstance(value, str) and bool(ACCOUNT_LABEL_RE.fullmatch(value))


def is_valid_flat_run_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and bool(RUN_ID_RE.fullmatch(value))
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize payload as strict canonical UTF-8 JSON (sorted keys, compact separators, no NaN)."""
    try:
        rendered = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise AnalysisExportError(
            "CANONICAL_JSON_ERROR",
            f"payload cannot be serialized as strict JSON: {exc}",
        ) from exc
    return rendered.encode("utf-8")


def canonical_json_sha256(payload: Any) -> str:
    return sha256_bytes(canonical_json_bytes(payload))


def _reject_duplicate_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise AnalysisExportError(
                "DUPLICATE_JSON_KEY",
                f"duplicate JSON object key rejected: {key!r}",
            )
        obj[key] = value
    return obj


def _reject_non_finite_constant(token: str) -> Any:
    raise AnalysisExportError(
        "NON_FINITE_JSON_NUMBER",
        f"non-finite JSON constant rejected: {token}",
    )


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise AnalysisExportError(
            "NON_FINITE_JSON_NUMBER",
            f"non-finite JSON number rejected: {token}",
        )
    return value


def load_strict_json_bytes(raw: bytes, *, label: str) -> Any:
    """Strictly decode UTF-8 JSON rejecting duplicate keys, NaN/Infinity/overflow, and trailing garbage."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AnalysisExportError(
            "INVALID_UTF8",
            f"{label} is not valid UTF-8",
        ) from exc
    if not text.strip():
        raise AnalysisExportError("INVALID_JSON", f"{label} is empty")
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_object_pairs,
            parse_constant=_reject_non_finite_constant,
            parse_float=_parse_finite_float,
        )
    except AnalysisExportError:
        raise
    except (ValueError, TypeError) as exc:
        raise AnalysisExportError(
            "INVALID_JSON",
            f"{label} is not valid JSON: {exc}",
        ) from exc


def read_regular_file_bytes_nofollow(path: Path, *, label: str, max_bytes: int | None = None) -> bytes:
    """Read a regular file once without following symlinks."""
    if path.is_symlink():
        raise AnalysisExportError("SYMLINK_REJECTED", f"{label} must not be a symlink")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise AnalysisExportError(
            "FILE_UNREADABLE",
            f"cannot safely open {label}: {type(exc).__name__}",
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AnalysisExportError("NOT_REGULAR_FILE", f"{label} must be a regular file")
        if max_bytes is not None and st.st_size > max_bytes:
            raise AnalysisExportError("FILE_TOO_LARGE", f"{label} exceeds size limit")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise AnalysisExportError("FILE_TOO_LARGE", f"{label} exceeds size limit")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def parse_utc_timestamp(value: Any, *, field_name: str) -> datetime:
    """Parse a timezone-aware ISO-8601 timestamp and normalize to UTC."""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise AnalysisExportError("INVALID_TIMESTAMP", f"{field_name} must be a trimmed ISO timestamp string")
    raw = value
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise AnalysisExportError("INVALID_TIMESTAMP", f"{field_name} is not a valid ISO timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise AnalysisExportError("INVALID_TIMESTAMP", f"{field_name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def format_utc_iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise AnalysisExportError("INVALID_TIMESTAMP", "timestamp must include a timezone")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def finite_decimal(value: Any, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise AnalysisExportError("INVALID_NUMBER", f"{field_name} must be a finite number")
    if isinstance(value, float) and not math.isfinite(value):
        raise AnalysisExportError("INVALID_NUMBER", f"{field_name} must be finite")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise AnalysisExportError("INVALID_NUMBER", f"{field_name} is not a valid decimal") from exc
    if not dec.is_finite():
        raise AnalysisExportError("INVALID_NUMBER", f"{field_name} must be finite")
    return dec


def decimal_precision(value: int | float | Decimal) -> int:
    if isinstance(value, bool):
        raise AnalysisExportError("INVALID_NUMBER", "bool is not a numeric value")
    if isinstance(value, int):
        return 0
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    dec = dec.normalize()
    exponent = dec.as_tuple().exponent
    if not isinstance(exponent, int):
        raise AnalysisExportError("INVALID_NUMBER", "non-finite decimal")
    return max(0, -exponent)


def require_exact_keys(
    obj: Any,
    *,
    required: set[str] | frozenset[str],
    label: str,
) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise AnalysisExportError("SCHEMA_VIOLATION", f"{label} must be a JSON object")
    actual = set(obj.keys())
    missing = sorted(required - actual)
    extra = sorted(actual - required)
    if missing or extra:
        raise AnalysisExportError(
            "SCHEMA_VIOLATION",
            f"{label} keys mismatch (missing={missing}, extra={extra})",
            details={"label": label, "missing": missing, "extra": extra},
        )
    return obj


def reject_forbidden_literals(
    payload: Any,
    forbidden_literals: Iterable[str] = (),
    *,
    context: str = "payload",
) -> None:
    """Reject exact real-account or forbidden literal substrings in string values."""
    cleaned = [item.strip() for item in forbidden_literals if isinstance(item, str) and item.strip()]
    if not cleaned:
        return
    patterns = [
        (lit, re.compile(rf"(?<![A-Za-z0-9_]){re.escape(lit)}(?![A-Za-z0-9_])", re.IGNORECASE))
        for lit in cleaned
    ]

    def _walk(obj: Any) -> None:
        if isinstance(obj, str):
            for lit, pat in patterns:
                if pat.search(obj):
                    raise AnalysisExportError(
                        "EGRESS_FORBIDDEN_LITERAL",
                        f"forbidden literal detected in {context}",
                        details={"context": context, "literal_length": len(lit)},
                    )
        elif isinstance(obj, Mapping):
            for k, v in obj.items():
                _walk(k)
                _walk(v)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                _walk(item)

    _walk(payload)


__all__ = [
    "ACCOUNT_LABEL_RE",
    "ALLOWED_ACCOUNT_ALIASES",
    "ALLOWED_BOUNDARY_PATHS",
    "ALLOWED_BOUNDARY_PATH_SET",
    "ALLOWED_CONFIG_SOURCES",
    "ALLOWED_MARKETS",
    "ALLOWED_STRATEGY_MODES",
    "AnalysisExportError",
    "EXPORT_BUNDLE_SCHEMA_VERSION",
    "EXPORTER_RULE_VERSION",
    "FACT_TABLE_SCHEMA_VERSION",
    "GAP_CODES",
    "MARKET_CURRENCY",
    "RUN_ID_RE",
    "SHA256_HEX_RE",
    "SNAPSHOT_SCHEMA_VERSION",
    "canonical_json_bytes",
    "canonical_json_sha256",
    "decimal_precision",
    "finite_decimal",
    "finite_number",
    "format_utc_iso",
    "is_sha256_hex",
    "is_valid_account_label",
    "is_valid_flat_run_id",
    "load_strict_json_bytes",
    "parse_utc_timestamp",
    "read_regular_file_bytes_nofollow",
    "reject_forbidden_literals",
    "require_exact_keys",
    "sha256_bytes",
]
