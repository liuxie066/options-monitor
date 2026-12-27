"""Pure domain contract, cursor codec, deduplication, and redaction for OM incidents."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
import hashlib
import json
import re
from typing import Any, Iterable, Mapping, Optional


INCIDENT_SCHEMA_VERSION = "om.incidents.v1"
PRODUCT_NAME = "om"
DEFAULT_INSTANCE_ID = "om-local"
CURSOR_VERSION = "v1"
DEFAULT_INCIDENTS_LIMIT = 100
MAX_INCIDENTS_LIMIT = 500
MAX_FINGERPRINT_LENGTH = 128
MAX_ERROR_REASON_LENGTH = 200

SEVERITY_VALUES: tuple[str, ...] = ("critical", "high", "medium", "low")
SEVERITY_RANK: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}
STATE_VALUES: tuple[str, ...] = ("active", "resolved")

# Strict OM logical account whitelist: lowercase alpha start, no dots/colons,
# and separately rejects 6+ consecutive digits to prevent broker acc_id leakage.
SAFE_ACCOUNT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
LONG_DIGITS_RE = re.compile(r"[0-9]{6,}")
NON_ACCOUNT_SENTINELS = frozenset({"all", "-", "system", "unknown", "none", "null"})

SAFE_ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
SAFE_INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
SAFE_STAGE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
SAFE_APP_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
SAFE_UNIT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$")
SAFE_REASON_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_:-]{1,63}$")
SAFE_MARKETS = frozenset({"us", "hk"})
SAFE_TRADE_INBOX_SOURCES = frozenset({"push", "backfill", "file", "lookup"})
CURSOR_TS_ASCII_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z$"
)

# Defense-in-depth redaction patterns for error_reason (never leak secrets/paths/PII).
_PEM_BLOCK_RE = re.compile(r"-----BEGIN [A-Z0-9 _-]+-----.*?-----END [A-Z0-9 _-]+-----|-----BEGIN [A-Z0-9 _-]+-----", re.IGNORECASE)
_AUTH_SCHEME_RE = re.compile(r"\b(?:Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"""["']?\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|bot[_-]?token|token|secret|app[_-]?secret|"""
    r"""password|passwd|pwd|credential|authorization|cookie|private[_-]?key|hmac[_-]?key|webhook(?:_url)?)\b["']?"""
    r"""\s*[:=]\s*(?:"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|[^\s,;\}\]]+)""",
    re.IGNORECASE,
)
_KNOWN_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|xox[baprs]-[A-Za-z0-9-]+|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}|cli_[A-Za-z0-9]{8,}|"
    r"ou_[A-Za-z0-9]{8,}|oc_[A-Za-z0-9]{8,}|futu:[A-Za-z0-9_-]+|acc_[0-9]+)(?![A-Za-z0-9])"
)
_URI_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://\S+", re.IGNORECASE)
_UNIX_PATH_RE = re.compile(
    r"(?:^|(?<=[\s(\['\"=:,]))(?:~/(?:[^\s,;'\")\]}]+)?|"
    r"/(?:Users|home|var|etc|tmp|opt|root|srv|private|Volumes|proc|sys|run|Library|usr|bin|sbin|dev|mnt|media)"
    r"(?:/[^\s,;'\")\]}]*)?|"
    r"/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+)"
)
_WINDOWS_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s,;'\")\]}]+")
_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.(?!service\b|timer\b|socket\b|target\b|mount\b|path\b)[A-Za-z]{2,}\b",
    re.IGNORECASE,
)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_LONG_OPAQUE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9+/_-])"
    r"(?=[A-Za-z0-9+/_-]{32,}={0,2}(?![A-Za-z0-9+/=_-]))"
    r"(?=[A-Za-z0-9+/_-]*[A-Za-z])"
    r"(?=[A-Za-z0-9+/_-]*\d)"
    r"[A-Za-z0-9+/_-]{32,}={0,2}"
    r"(?![A-Za-z0-9+/=_-])"
)
_STRUCTURED_UNIT_FIELD_RE = re.compile(
    r"\b(unit|inactive_services|inactive_timers)=((?:[A-Za-z0-9._@-]|<redacted(?:-[a-z]+)?>|,)+)"
)
_UNIT_SUFFIX_RE = re.compile(r"\.(?:service|timer|socket|target|plist)$", re.IGNORECASE)
# Cross-separator ('.', '-', '_', '@') mixed alphanumeric stem check for unit names >= 32 chars.
_UNIT_OPAQUE_STEM_RE = re.compile(
    r"^(?=[A-Za-z0-9._@-]{32,}$)(?=[A-Za-z0-9._@-]*[A-Za-z])(?=[A-Za-z0-9._@-]*\d)[A-Za-z0-9._@-]{32,}$"
)
# Strict whitelist of known OM/Mino/Futu service/timer naming structures allowed to bypass
# _LONG_OPAQUE_TOKEN_RE (at most one short lowercase suffix [a-z]{1,8}[0-9]{0,2}; never
# arbitrary multi-segment underscore or multi-alphanumeric high-entropy token patterns).
_SAFE_KNOWN_STRUCTURED_UNIT_RE = re.compile(
    r"^(?:"
    r"options-monitor-(?:tick-(?:us|hk)|trade-intake(?:-[a-z]{1,8}[0-9]{0,2})?|feishu-ws|wechat-clawbot|auto-upgrade|upgrade|opend|monitor|worker(?:-[a-z]{1,8}[0-9]{0,2})?)\.(?:service|timer|socket|target)"
    r"|om-(?:tick-(?:us|hk)|trade-intake(?:-[a-z]{1,8}[0-9]{0,2})?|feishu-ws|wechat-clawbot|analysis-modeb@[a-z]{1,8}[0-9]{0,2}|opend|monitor|worker(?:-[a-z]{1,8}[0-9]{0,2})?)\.(?:service|timer|socket|target)"
    r"|mino-(?:monitor|worker|tick|bot|feishu-ws)(?:-[a-z]{1,8}[0-9]{0,2})?\.(?:service|timer|socket|target)"
    r"|futu-opend(?:-[a-z]{1,8}[0-9]{0,2})?\.(?:service|timer|socket|target)"
    r"|com\.(?:options-monitor|om)\.(?:tick-(?:us|hk)|trade-intake(?:-[a-z]{1,8}[0-9]{0,2})?|feishu-ws|wechat-clawbot|auto-upgrade|upgrade|opend|monitor)(?:\.plist)?"
    r"|opend(?:\.(?:service|timer))?"
    r")$"
)
_MAX_UTC_DATETIME = datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)

EVENT_LEGACY_REQUIRED_KEYS: tuple[str, ...] = (
    "product",
    "instance",
    "severity",
    "error_code",
    "fingerprint",
    "summary",
    "occurred_at",
    "first_seen_at",
    "occurrence_count",
    "source",
    "account",
    "suggested_readback_cmd",
)
EVENT_OPTIONAL_EXTENSION_KEYS: tuple[str, ...] = (
    "app_version",
    "error_reason",
    "state",
)
EVENT_ALLOWED_KEYS: tuple[str, ...] = (
    *EVENT_LEGACY_REQUIRED_KEYS,
    *EVENT_OPTIONAL_EXTENSION_KEYS,
)


class IncidentCursorError(ValueError):
    """Raised when an incremental incident cursor is malformed or invalid."""

    code = "INVALID_CURSOR"
    status_code = 400

    def __init__(self, message: str = "invalid incident cursor") -> None:
        self.details: dict[str, Any] = {}
        super().__init__(f"{self.code}: {message}")


def normalize_timestamp_to_utc(
    value: Any,
    *,
    naive_tz: tzinfo = UTC,
) -> Optional[datetime]:
    """Parse an ISO8601 timestamp or datetime into a timezone-aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue
            if dt is None:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=naive_tz)
    try:
        return dt.astimezone(UTC)
    except (OverflowError, ValueError, OSError):
        return None


def timestamp_ms_to_utc(value: Any) -> Optional[datetime]:
    """Convert a positive Unix millisecond timestamp into UTC datetime, or None if invalid."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None


def format_utc_microseconds(dt: datetime) -> str:
    """Format a datetime as canonical fixed-width 6-digit microsecond UTC RFC3339."""
    utc_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utc_day_start(dt: datetime) -> datetime:
    """Return 00:00:00.000000Z of the UTC calendar day for dt."""
    utc_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return datetime(utc_dt.year, utc_dt.month, utc_dt.day, tzinfo=UTC)


def sanitize_account(value: Any) -> Optional[str]:
    """Validate an OM logical account label against strict redaction whitelist rules."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in NON_ACCOUNT_SENTINELS:
        return None
    if not SAFE_ACCOUNT_RE.fullmatch(text):
        return None
    if LONG_DIGITS_RE.search(text) is not None:
        return None
    return text


def sanitize_error_code(value: Any, *, fallback: str = "RUNTIME_FAULT") -> str:
    """Validate an uppercase machine error code, falling back safely if invalid."""
    if value is None:
        return fallback
    text = str(value).strip().upper()
    if not text or not SAFE_ERROR_CODE_RE.fullmatch(text):
        return fallback
    return text


def sanitize_instance_id(value: Any) -> Optional[str]:
    """Validate an instance identifier against the safe whitelist regex."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or not SAFE_INSTANCE_RE.fullmatch(text):
        return None
    return text


def sanitize_market(value: Any) -> Optional[str]:
    """Validate a market key against the controlled us/hk whitelist."""
    if value is None:
        return None
    text = str(value).strip().lower()
    return text if text in SAFE_MARKETS else None


def sanitize_stage(value: Any, *, fallback: str = "unknown") -> str:
    """Validate an operational stage token against the safe lowercase whitelist."""
    if value is None:
        return fallback
    text = str(value).strip().lower()
    if not text or not SAFE_STAGE_RE.fullmatch(text):
        return fallback
    return text


def sanitize_app_version(value: Any) -> Optional[str]:
    """Validate an application version string against the safe version whitelist."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or not SAFE_APP_VERSION_RE.fullmatch(text):
        return None
    if LONG_DIGITS_RE.search(text) is not None:
        return None
    return text


def sanitize_state(value: Any, *, fallback: str = "active") -> str:
    """Validate incident lifecycle state against ('active', 'resolved')."""
    text = str(value or "").strip().lower()
    if text in STATE_VALUES:
        return text
    return fallback if fallback in STATE_VALUES else "active"


def sanitize_unit_name(value: Any) -> Optional[str]:
    """Validate a service/timer unit identifier without leaking paths, long IDs, or opaque tokens."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or ".." in text or "/" in text or "\\" in text:
        return None
    if not SAFE_UNIT_NAME_RE.fullmatch(text):
        return None
    if LONG_DIGITS_RE.search(text) is not None:
        return None
    if _KNOWN_TOKEN_RE.search(text) is not None:
        return None
    if _has_long_opaque_unit_stem(text) and not _is_safe_structured_unit_token(text):
        return None
    return text


def sanitize_reason_token(value: Any) -> Optional[str]:
    """Validate a controlled machine reason token (e.g. 'TICK_EXEC_FAILED:child_exit'); drop arbitrary free text."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or not SAFE_REASON_TOKEN_RE.fullmatch(text):
        return None
    if LONG_DIGITS_RE.search(text) is not None:
        return None
    if _KNOWN_TOKEN_RE.search(text) is not None:
        return None
    if _LONG_OPAQUE_TOKEN_RE.search(text) is not None:
        return None
    return text


def contains_sensitive_token(value: str) -> bool:
    """Return True if value contains a known credential/token, 6+ consecutive digits, or a 32+ char opaque mixed token."""
    if not value:
        return False
    if LONG_DIGITS_RE.search(value) is not None:
        return True
    if _KNOWN_TOKEN_RE.search(value) is not None:
        return True
    if _LONG_OPAQUE_TOKEN_RE.search(value) is not None:
        return True
    return False


def _has_long_opaque_unit_stem(unit: str) -> bool:
    """Return True if unit contains a 32+ char mixed letter/digit token across '.', '-', '_', or '@'."""
    if not unit:
        return False
    if _LONG_OPAQUE_TOKEN_RE.search(unit) is not None:
        return True
    stem = _UNIT_SUFFIX_RE.sub("", unit)
    return _UNIT_OPAQUE_STEM_RE.fullmatch(stem) is not None


def _is_safe_structured_unit_token(unit: str) -> bool:
    """True only for explicitly whitelisted OM/Mino/Futu service/timer unit structures."""
    if not unit or ".." in unit or "/" in unit or "\\" in unit:
        return False
    if LONG_DIGITS_RE.search(unit) is not None:
        return False
    if _KNOWN_TOKEN_RE.search(unit) is not None:
        return False
    return _SAFE_KNOWN_STRUCTURED_UNIT_RE.fullmatch(unit) is not None


def _safe_add_one_microsecond(ts: datetime) -> datetime:
    """Advance timestamp by 1 microsecond without overflowing datetime.max."""
    if ts >= _MAX_UTC_DATETIME:
        return _MAX_UTC_DATETIME
    return ts + timedelta(microseconds=1)


def sanitize_error_reason(
    value: Any,
    *,
    max_len: int = MAX_ERROR_REASON_LENGTH,
) -> Optional[str]:
    """Redact secrets, credentials, tokens, paths, and PII from a concise root-cause string."""
    if value is None:
        return None
    raw = str(value)
    cleaned = "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else " " for ch in raw)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None

    for pattern, repl in (
        (_PEM_BLOCK_RE, "<redacted>"),
        (_AUTH_SCHEME_RE, "<redacted>"),
        (_KV_SECRET_RE, "<redacted>"),
        (_KNOWN_TOKEN_RE, "<redacted>"),
        (_URI_RE, "<redacted-uri>"),
        (_UNIX_PATH_RE, "<path>"),
        (_WINDOWS_PATH_RE, "<path>"),
        (_EMAIL_RE, "<redacted-email>"),
        (_IPV4_RE, "<redacted-ip>"),
        (LONG_DIGITS_RE, "<redacted-id>"),
    ):
        cleaned = pattern.sub(repl, cleaned)

    # Process structured unit lists item-by-item:
    # - Whitelisted OM/Mino/Futu units (e.g. options-monitor-trade-intake-lx01.service) are
    #   protected individually from _LONG_OPAQUE_TOKEN_RE even when mixed with other units;
    # - Non-whitelisted units with long mixed alphanumeric stems (across '.', '-', '_', '@')
    #   are redacted immediately;
    # - Other plain non-token units (e.g. options-monitor-report-config-review.service) pass through.
    protected_units: list[str] = []

    def _process_unit_field(match: re.Match[str]) -> str:
        field_name = match.group(1)
        raw_units = match.group(2).split(",")
        processed: list[str] = []
        for raw_u in raw_units:
            if not raw_u:
                continue
            if _is_safe_structured_unit_token(raw_u):
                idx = len(protected_units)
                protected_units.append(raw_u)
                processed.append(f"__SAFEUNIT{idx}__")
            elif _has_long_opaque_unit_stem(raw_u):
                processed.append("<redacted>")
            else:
                processed.append(raw_u)
        return f"{field_name}={','.join(processed)}"

    cleaned = _STRUCTURED_UNIT_FIELD_RE.sub(_process_unit_field, cleaned)
    cleaned = _LONG_OPAQUE_TOKEN_RE.sub("<redacted>", cleaned)
    for idx, original in enumerate(protected_units):
        cleaned = cleaned.replace(f"__SAFEUNIT{idx}__", original)

    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None

    # If redaction stripped away all substantive text, return None instead of a noise placeholder.
    residual = re.sub(r"<redacted(?:-[a-z]+)?>|<path>", "", cleaned)
    residual = re.sub(r"[\s:;,.!?()\[\]{}'\"/|\\=-]+", "", residual)
    if not residual:
        return None

    if len(cleaned) > max_len:
        cleaned = cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def sanitize_trade_inbox_source(value: Any) -> str:
    """Map trade_inbox.source onto the strict controlled enum."""
    text = str(value or "").strip().lower()
    return text if text in SAFE_TRADE_INBOX_SOURCES else "other"


def normalize_unit_category(unit: Any) -> str:
    """Map system_alerts.unit onto a controlled component category without leaking raw values."""
    raw = str(unit or "").strip().lower()
    if raw == "opend" or "opend" in raw:
        return "opend"
    if "trade-intake" in raw or "trade_intake" in raw:
        return "trade_intake"
    if "tick" in raw:
        return "tick"
    return "service"


def compute_incident_fingerprint(category: str, error_code: str, scope_key: str) -> str:
    """Compute a deterministic, redacted deduplication fingerprint."""
    canonical = json.dumps(
        [
            PRODUCT_NAME,
            CURSOR_VERSION,
            str(category).strip().lower(),
            str(error_code).strip().upper(),
            str(scope_key).strip().lower(),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"sha256:{digest}"


def encode_cursor(ts_utc: datetime, fingerprint: str) -> str:
    """Encode an opaque, URL-safe, versioned incremental cursor."""
    payload = json.dumps(
        {
            "fp": str(fingerprint),
            "ts": format_utc_microseconds(ts_utc),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{CURSOR_VERSION}:{encoded}"


def decode_cursor(raw: str) -> tuple[datetime, str]:
    """Strictly decode and validate a v1 incident cursor; fail closed on any anomaly."""
    if not isinstance(raw, str):
        raise IncidentCursorError("cursor must be a string")
    text = raw.strip()
    if not text or text != raw:
        raise IncidentCursorError("cursor must not be empty or contain surrounding whitespace")
    prefix = f"{CURSOR_VERSION}:"
    if not text.startswith(prefix):
        raise IncidentCursorError(f"cursor must start with '{prefix}'")
    token = text[len(prefix):]
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise IncidentCursorError("cursor payload is not valid base64url")
    padding = "=" * ((4 - len(token) % 4) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode((token + padding).encode("ascii"))
        parsed = json.loads(decoded_bytes.decode("utf-8"))
    except Exception as exc:
        raise IncidentCursorError("cursor payload could not be decoded") from exc
    if not isinstance(parsed, dict) or set(parsed.keys()) != {"ts", "fp"}:
        raise IncidentCursorError("cursor payload must contain exact keys 'ts' and 'fp'")
    ts_raw = parsed.get("ts")
    fp_raw = parsed.get("fp")
    if not isinstance(ts_raw, str) or not isinstance(fp_raw, str):
        raise IncidentCursorError("cursor 'ts' and 'fp' must be strings")
    if len(fp_raw) > MAX_FINGERPRINT_LENGTH or any(ord(ch) < 32 for ch in fp_raw):
        raise IncidentCursorError("cursor 'fp' is invalid")
    if not CURSOR_TS_ASCII_RE.fullmatch(ts_raw):
        raise IncidentCursorError("cursor 'ts' must be an ASCII UTC RFC3339 timestamp ending in 'Z'")
    ts_utc = normalize_timestamp_to_utc(ts_raw)
    if ts_utc is None:
        raise IncidentCursorError("cursor 'ts' is not a valid calendar timestamp")
    return ts_utc, fp_raw


EMPTY_BASELINE_CURSOR: str = encode_cursor(datetime(1970, 1, 1, tzinfo=UTC), "")


@dataclass(frozen=True)
class IncidentCandidate:
    """Internal candidate incident before fingerprint deduplication and cursor slicing."""

    category: str
    error_code: str
    scope_key: str
    severity: str
    occurred_at_utc: datetime
    first_seen_at_utc: datetime
    source: str
    account: Optional[str]
    summary: str
    suggested_readback_cmd: str
    occurrence_count: int = 1
    fingerprint_override: Optional[str] = None
    app_version: Optional[str] = None
    error_reason: Optional[str] = None
    state: str = "active"
    observed_at_utc: Optional[datetime] = None
    sub_key: Optional[str] = None

    @property
    def effective_observed_at_utc(self) -> datetime:
        return self.observed_at_utc or self.occurred_at_utc

    @property
    def fingerprint(self) -> str:
        if self.fingerprint_override:
            return self.fingerprint_override
        safe_code = sanitize_error_code(self.error_code, fallback="RUNTIME_FAULT")
        return compute_incident_fingerprint(self.category, safe_code, self.scope_key)


def _format_aggregated_summary(base_summary: str, total_occurrences: int) -> str:
    if total_occurrences <= 1:
        return base_summary
    if base_summary.endswith("."):
        return f"{base_summary[:-1]} ({total_occurrences} occurrences)."
    return f"{base_summary} ({total_occurrences} occurrences)."


def _readback_specificity(cmd: str) -> int:
    score = 0
    if "--type " in cmd:
        score += 3
    if "--account " in cmd:
        score += 2
    if "--market " in cmd:
        score += 2
    if "--config-key " in cmd:
        score += 1
    if "--include-service-status" in cmd:
        score += 1
    return score


def aggregate_and_slice_incidents(
    candidates: Iterable[IncidentCandidate],
    *,
    instance: str,
    since_cursor: Optional[str] = None,
    limit: int = DEFAULT_INCIDENTS_LIMIT,
    app_version: Optional[str] = None,
    include_resolved: bool = True,
) -> dict[str, Any]:
    """Aggregate candidates by fingerprint, filter by cursor, slice, and project contract fields."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_INCIDENTS_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_INCIDENTS_LIMIT}")

    resolved_instance = sanitize_instance_id(instance) or DEFAULT_INSTANCE_ID
    default_app_version = sanitize_app_version(app_version)
    parsed_cursor: Optional[tuple[datetime, str]] = None
    canonical_since: Optional[str] = None
    if since_cursor is not None:
        parsed_cursor = decode_cursor(since_cursor)
        canonical_since = encode_cursor(parsed_cursor[0], parsed_cursor[1])

    grouped: dict[str, list[IncidentCandidate]] = {}
    for item in candidates:
        if item.severity not in SEVERITY_RANK:
            continue
        grouped.setdefault(item.fingerprint, []).append(item)

    aggregated: list[tuple[datetime, str, dict[str, Any]]] = []
    for fp, items in grouped.items():
        # Level 1: Arbitrate lifecycle state independently per sub_key (e.g. per concrete service unit
        # sharing one backward-compatible v1 fingerprint) using actual observation timestamps.
        # On equal observation timestamp, "active" fails safe ahead of "resolved".
        by_sub: dict[str, list[IncidentCandidate]] = {}
        for c in items:
            by_sub.setdefault(c.sub_key or "", []).append(c)

        active_sub_results: list[tuple[datetime, list[IncidentCandidate]]] = []
        resolved_sub_results: list[tuple[datetime, list[IncidentCandidate]]] = []
        for sub_items in by_sub.values():
            sub_max_obs = max(c.effective_observed_at_utc for c in sub_items)
            sub_latest = [c for c in sub_items if c.effective_observed_at_utc == sub_max_obs]
            sub_state = (
                "active"
                if any(sanitize_state(c.state) == "active" for c in sub_latest)
                else "resolved"
            )
            sub_winning = [c for c in sub_items if sanitize_state(c.state) == sub_state]
            sub_losing = [c for c in sub_items if sanitize_state(c.state) != sub_state]
            sub_occurred = max(c.occurred_at_utc for c in sub_winning)
            # Stable reopen anchor: when a day-anchored active candidate (e.g. legacy S2 without
            # episode_started_at) supersedes a same-day resolved candidate (e.g. S1 recovery),
            # anchor occurred_at deterministically at min(max_resolved_ts + 1µs, datetime.max)
            # so incremental cursors never miss the reopen and subsequent retries do not drift.
            if sub_state == "active" and sub_losing:
                max_resolved_ts = max(c.occurred_at_utc for c in sub_losing)
                if sub_occurred <= max_resolved_ts and sub_max_obs >= max_resolved_ts:
                    sub_occurred = _safe_add_one_microsecond(max_resolved_ts)
            if sub_state == "active":
                active_sub_results.append((sub_occurred, sub_winning))
            else:
                resolved_sub_results.append((sub_occurred, sub_winning))

        # Level 2: Roll up sub_key verdicts under the v1 fingerprint.
        # As long as ANY sub_key remains active, the fingerprint stays active and summarizes
        # ONLY active sub_keys; resolved is emitted only when ALL sub_keys are resolved.
        if active_sub_results:
            resolved_state = "active"
            winning_items = [c for _occ, grp in active_sub_results for c in grp]
            latest_occurred = max(occ for occ, _grp in active_sub_results)
        else:
            resolved_state = "resolved"
            winning_items = [c for _occ, grp in resolved_sub_results for c in grp]
            latest_occurred = max(occ for occ, _grp in resolved_sub_results)

        if not include_resolved and resolved_state == "resolved":
            continue

        primary = max(
            winning_items,
            key=lambda c: (
                SEVERITY_RANK[c.severity],
                c.effective_observed_at_utc,
                c.occurred_at_utc,
                _readback_specificity(c.suggested_readback_cmd),
                c.source,
            ),
        )
        first_seen = min(c.first_seen_at_utc for c in winning_items)
        if first_seen > latest_occurred:
            first_seen = latest_occurred
        total_occurrences = sum(max(1, int(c.occurrence_count)) for c in winning_items)
        best_cmd = max(
            (c.suggested_readback_cmd for c in winning_items),
            key=lambda cmd: (_readback_specificity(cmd), len(cmd)),
        )
        safe_acc = sanitize_account(primary.account)
        if safe_acc is None:
            for c in winning_items:
                safe_acc = sanitize_account(c.account)
                if safe_acc is not None:
                    break
        safe_code = sanitize_error_code(primary.error_code, fallback="RUNTIME_FAULT")
        summary = _format_aggregated_summary(primary.summary, total_occurrences)

        # App version: prefer winning candidate version if provided, else collector's repo version.
        resolved_app_version = sanitize_app_version(primary.app_version)
        if resolved_app_version is None:
            for c in sorted(
                winning_items,
                key=lambda item: (item.effective_observed_at_utc, SEVERITY_RANK[item.severity]),
                reverse=True,
            ):
                resolved_app_version = sanitize_app_version(c.app_version)
                if resolved_app_version is not None:
                    break
        if resolved_app_version is None:
            resolved_app_version = default_app_version

        # Error reason: ONLY from winning-state candidates so a stale/losing resolved item
        # never overrides an active fault's reason (and vice versa). When multiple distinct
        # winning candidates share one backward-compatible v1 fingerprint (e.g. multiple
        # failed services under unit:service), join their distinct reasons deterministically.
        distinct_winning_reasons: list[str] = []
        for c in winning_items:
            safe_r = sanitize_error_reason(c.error_reason)
            if safe_r is not None and safe_r not in distinct_winning_reasons:
                distinct_winning_reasons.append(safe_r)
        if not distinct_winning_reasons:
            resolved_error_reason = None
        elif len(distinct_winning_reasons) == 1:
            resolved_error_reason = distinct_winning_reasons[0]
        else:
            resolved_error_reason = sanitize_error_reason(" | ".join(sorted(distinct_winning_reasons)))

        event: dict[str, Any] = {
            "product": PRODUCT_NAME,
            "instance": resolved_instance,
            "severity": primary.severity,
            "error_code": safe_code,
            "fingerprint": fp,
            "summary": summary,
            "occurred_at": format_utc_microseconds(latest_occurred),
            "first_seen_at": format_utc_microseconds(first_seen),
            "occurrence_count": total_occurrences,
            "source": primary.source,
            "account": safe_acc,
            "suggested_readback_cmd": best_cmd,
            "app_version": resolved_app_version,
            "error_reason": resolved_error_reason,
            "state": resolved_state,
        }
        projected = {key: event[key] for key in EVENT_ALLOWED_KEYS}
        aggregated.append((latest_occurred, fp, projected))

    aggregated.sort(key=lambda row: (row[0], row[1]))

    if parsed_cursor is not None:
        cursor_ts, cursor_fp = parsed_cursor
        filtered = [row for row in aggregated if (row[0], row[1]) > (cursor_ts, cursor_fp)]
    else:
        filtered = aggregated

    page = filtered[:limit]
    has_more = len(filtered) > len(page)

    if page:
        last_ts, last_fp, _ = page[-1]
        next_cursor = encode_cursor(last_ts, last_fp)
    elif canonical_since is not None:
        next_cursor = canonical_since
    else:
        next_cursor = EMPTY_BASELINE_CURSOR

    incidents = [row[2] for row in page]
    return {
        "schema_version": INCIDENT_SCHEMA_VERSION,
        "product": PRODUCT_NAME,
        "instance": resolved_instance,
        "read_only": True,
        "since": canonical_since,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "count": len(incidents),
        "incidents": incidents,
    }


def is_valid_event_keys(
    event: Mapping[str, Any],
    *,
    require_extensions: bool = False,
) -> bool:
    """Validate an om.incidents.v1 event key set; reader-compatible with legacy 12-key payloads."""
    keys = tuple(event.keys())
    if require_extensions:
        return keys == EVENT_ALLOWED_KEYS
    key_set = set(keys)
    return set(EVENT_LEGACY_REQUIRED_KEYS).issubset(key_set) and key_set.issubset(set(EVENT_ALLOWED_KEYS))


__all__ = [
    "CURSOR_TS_ASCII_RE",
    "CURSOR_VERSION",
    "DEFAULT_INCIDENTS_LIMIT",
    "DEFAULT_INSTANCE_ID",
    "EMPTY_BASELINE_CURSOR",
    "EVENT_ALLOWED_KEYS",
    "EVENT_LEGACY_REQUIRED_KEYS",
    "EVENT_OPTIONAL_EXTENSION_KEYS",
    "INCIDENT_SCHEMA_VERSION",
    "IncidentCandidate",
    "IncidentCursorError",
    "LONG_DIGITS_RE",
    "MAX_ERROR_REASON_LENGTH",
    "MAX_FINGERPRINT_LENGTH",
    "MAX_INCIDENTS_LIMIT",
    "NON_ACCOUNT_SENTINELS",
    "PRODUCT_NAME",
    "SAFE_ACCOUNT_RE",
    "SAFE_APP_VERSION_RE",
    "SAFE_ERROR_CODE_RE",
    "SAFE_INSTANCE_RE",
    "SAFE_MARKETS",
    "SAFE_REASON_TOKEN_RE",
    "SAFE_STAGE_RE",
    "SAFE_TRADE_INBOX_SOURCES",
    "SAFE_UNIT_NAME_RE",
    "SEVERITY_RANK",
    "SEVERITY_VALUES",
    "STATE_VALUES",
    "aggregate_and_slice_incidents",
    "compute_incident_fingerprint",
    "contains_sensitive_token",
    "decode_cursor",
    "encode_cursor",
    "format_utc_microseconds",
    "is_valid_event_keys",
    "normalize_timestamp_to_utc",
    "normalize_unit_category",
    "sanitize_account",
    "sanitize_app_version",
    "sanitize_error_code",
    "sanitize_error_reason",
    "sanitize_instance_id",
    "sanitize_market",
    "sanitize_reason_token",
    "sanitize_stage",
    "sanitize_state",
    "sanitize_trade_inbox_source",
    "sanitize_unit_name",
    "timestamp_ms_to_utc",
    "utc_day_start",
]
