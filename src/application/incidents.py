"""Strictly read-only, zero-write runtime fault incident collector for Options Monitor."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import errno
import json
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any, Callable, Mapping, Optional, TypeVar

from domain.domain.incidents import (
    DEFAULT_INCIDENTS_LIMIT,
    DEFAULT_INSTANCE_ID,
    IncidentCandidate,
    MAX_INCIDENTS_LIMIT,
    aggregate_and_slice_incidents,
    decode_cursor,
    normalize_timestamp_to_utc,
    normalize_unit_category,
    sanitize_account,
    sanitize_error_code,
    sanitize_instance_id,
    sanitize_market,
    sanitize_stage,
    sanitize_trade_inbox_source,
    timestamp_ms_to_utc,
    utc_day_start,
)
from src.application.agent_tool_contracts import AgentToolError
from src.application.quality.model import validated_quality_status
from src.application.runtime_paths import resolve_runtime_root

_T = TypeVar("_T")

MAX_STATE_FILE_BYTES = 16 * 1024 * 1024  # 16 MiB safety cap
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)

_CRITICAL_ERROR_CODES = frozenset({
    "SERVICE_TERMINAL_FAILURE",
    "OM_SERVICE_INACTIVE",
    "OPEND_LOGIN_ACTION_REQUIRED",
    "OPEND_NEEDS_PHONE_VERIFY",
    "OPEND_NEEDS_PIC_VERIFY",
    "OPEND_LOGIN_INVALID",
    "LEDGER_REPLAY_MISMATCH",
    "LEDGER_REPLAY_EMPTY",
    "LEDGER_CONFLICT_DETECTED",
    "LEDGER_PROJECTION_VERIFY_FAILED",
    "LEDGER_DB_UNREADABLE",
    "BROKER_DEAL_LOCAL_EVENT_MISSING",
})

_HIGH_ERROR_CODES = frozenset({
    "TICK_EXEC_FAILED",
    "TICK_TIMEOUT",
    "TICK_PREFLIGHT_FAILED",
    "TICK_START_FAILED",
    "TICK_EVIDENCE_INCOMPLETE",
    "TIMER_INACTIVE",
    "OPEND_UNHEALTHY",
    "OPEND_PORT_CLOSED",
    "OPEND_QOT_NOT_LOGINED",
    "OPEND_TRD_NOT_LOGINED",
    "OPEND_NOT_READY",
    "OPEND_API_ERROR",
    "TRADE_INTAKE_UNAVAILABLE",
    "TRADE_INTAKE_PROCESS_DOWN",
    "TRADE_INTAKE_HEARTBEAT_STALE",
    "LISTENER_HEARTBEAT_STALE",
    "POSITION_DIVERGENCE_PERSISTENT",
    "POSITION_CONTRACT_TERMS_DRIFT",
    "POSITION_IDENTITY_INCOMPLETE",
    "INTAKE_PENDING_OVERDUE",
    "INTAKE_UNRESOLVED_ROWS",
    "LIFECYCLE_EVIDENCE_OVERDUE",
    "CURRENT_LIFECYCLE_QUALITY_BLOCKED",
    "TRADE_INBOX_IDENTITY_NEEDS_REVIEW",
    "TRADE_INBOX_CONFLICT",
    "TRADE_INBOX_RETRY_EXHAUSTED",
    "TRADE_INBOX_DB_UNREADABLE",
    "SYSTEM_ALERT_STATE_UNREADABLE",
    "QUALITY_ARTIFACT_UNREADABLE",
})

_MEDIUM_ERROR_CODES = frozenset({
    "OPEND_RATE_LIMIT",
    "NOTIFICATION_DELIVERY_UNCONFIRMED",
    "TRADE_RECEIPT_UNCONFIRMED",
    "SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED",
    "SCAN_UNAVAILABLE_RATE_CRITICAL",
})

_OPEND_FAMILY_CODES = frozenset({"OPEND_LOGIN_ACTION_REQUIRED", "OPEND_UNHEALTHY"})
_EXCLUDED_QUALITY_CHECKS = frozenset({"OM-LCY-003", "OM-LCY-SHADOW-001"})
_EXCLUDED_QUALITY_REASONS = frozenset({"LEGACY_EVIDENCE_GAP", "CURRENT_DECISION_QUALITY_MISMATCH"})


@dataclass(frozen=True)
class _IncidentPaths:
    runtime_root: Path
    shared_state_dir: Path
    ledger_db_path: Path
    inbox_db_path: Path


def _severity_for_code(error_code: str) -> str:
    code = sanitize_error_code(error_code, fallback="RUNTIME_FAULT")
    if code in _CRITICAL_ERROR_CODES:
        return "critical"
    if code in _HIGH_ERROR_CODES:
        return "high"
    if code in _MEDIUM_ERROR_CODES:
        return "medium"
    return "medium"


def _lstat_mtime_utc(path: Path) -> datetime:
    try:
        return datetime.fromtimestamp(os.lstat(path).st_mtime, tz=UTC)
    except OSError:
        return _EPOCH_UTC


def _read_json_readonly(
    path: Path,
    *,
    follow_symlinks: bool = False,
) -> tuple[str, Optional[dict[str, Any]], Optional[datetime]]:
    """Read a JSON object without ever creating dirs/files/locks or following untrusted symlinks."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if not follow_symlinks and hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return "missing", None, None
    except NotADirectoryError:
        return "missing", None, None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return "missing", None, None
        return "unreadable", None, _lstat_mtime_utc(path)

    mtime_utc = _EPOCH_UTC
    try:
        info = os.fstat(fd)
        mtime_utc = datetime.fromtimestamp(info.st_mtime, tz=UTC)
        if not stat.S_ISREG(info.st_mode):
            return "unreadable", None, mtime_utc
        if info.st_size > MAX_STATE_FILE_BYTES:
            return "unreadable", None, mtime_utc
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(MAX_STATE_FILE_BYTES + 1)
        if len(raw) > MAX_STATE_FILE_BYTES:
            return "unreadable", None, mtime_utc
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            return "unreadable", None, mtime_utc
        return "ok", parsed, mtime_utc
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return "unreadable", None, mtime_utc
    finally:
        if fd >= 0:
            os.close(fd)


def _resolve_profile_path(raw: str | Path, *, repo_root: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (repo_root / path).resolve()
    return path


def _load_explicit_profile(profile_path: str | Path, *, repo_root: Path) -> tuple[Path, dict[str, Any]]:
    resolved = _resolve_profile_path(profile_path, repo_root=repo_root)
    status, data, _mtime = _read_json_readonly(resolved, follow_symlinks=True)
    if status == "missing":
        raise AgentToolError(code="CONFIG_ERROR", message=f"service profile not found: {resolved.name}")
    if status != "ok" or data is None:
        raise AgentToolError(code="CONFIG_ERROR", message=f"service profile is unreadable or invalid: {resolved.name}")
    return resolved, data


def _resolve_relative_to(value: Any, *, anchor: Path) -> Optional[Path]:
    raw = str(value or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (anchor / path).resolve()
    else:
        path = path.resolve()
    return path


def _resolve_incident_paths(
    *,
    repo_root: Path,
    runtime_root: str | Path | None = None,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    profile_path: str | Path | None = None,
) -> _IncidentPaths:
    profile_runtime_root: Optional[Path] = None
    profile_shared_state: Optional[Path] = None
    if profile_path is not None and str(profile_path).strip():
        resolved_profile, profile = _load_explicit_profile(profile_path, repo_root=repo_root)
        profile_anchor = resolved_profile.resolve().parent
        paths_section = profile.get("paths") if isinstance(profile.get("paths"), dict) else {}
        profile_shared_state = _resolve_relative_to(
            paths_section.get("shared_state_dir") or profile.get("shared_state_dir"),
            anchor=profile_anchor,
        )
        profile_runtime_root = _resolve_relative_to(profile.get("runtime_root"), anchor=profile_anchor)
        if profile_runtime_root is None:
            if (
                profile_shared_state is not None
                and profile_shared_state.name == "state"
                and profile_shared_state.parent.name == "output_shared"
            ):
                profile_runtime_root = profile_shared_state.parent.parent
            else:
                profile_runtime_root = profile_anchor

    explicit_root = str(runtime_root).strip() if runtime_root is not None and str(runtime_root).strip() else None
    if explicit_root:
        resolved_runtime_root = Path(explicit_root).expanduser().resolve()
        shared_state_dir = (resolved_runtime_root / "output_shared" / "state").resolve()
    elif profile_runtime_root is not None:
        resolved_runtime_root = profile_runtime_root
        shared_state_dir = profile_shared_state or (resolved_runtime_root / "output_shared" / "state").resolve()
    elif config_path is not None and str(config_path).strip():
        cfg = Path(config_path).expanduser()
        if not cfg.is_absolute():
            cfg = (repo_root / cfg).resolve()
        else:
            cfg = cfg.resolve()
        resolved_runtime_root = cfg.parent
        shared_state_dir = (resolved_runtime_root / "output_shared" / "state").resolve()
    else:
        resolved_runtime_root = resolve_runtime_root(repo_root=repo_root).runtime_root
        shared_state_dir = (resolved_runtime_root / "output_shared" / "state").resolve()

    if db_path is not None and str(db_path).strip():
        ledger_db = Path(db_path).expanduser()
        if not ledger_db.is_absolute():
            ledger_db = Path(os.path.abspath(repo_root / ledger_db))
        else:
            ledger_db = Path(os.path.abspath(ledger_db))
    else:
        ledger_db = shared_state_dir / "option_positions.sqlite3"

    inbox_db = ledger_db.with_name(ledger_db.name + ".trade_intake_inbox.sqlite3")
    return _IncidentPaths(
        runtime_root=resolved_runtime_root,
        shared_state_dir=shared_state_dir,
        ledger_db_path=ledger_db,
        inbox_db_path=inbox_db,
    )


def resolve_readback_market(
    event_market: Optional[str],
    *,
    explicit_config_key: Optional[str],
    runtime_root: Path,
) -> Optional[str]:
    """Deterministically select a valid us/hk market for readback commands without writing."""
    safe_event = sanitize_market(event_market)
    if safe_event is not None:
        return safe_event
    safe_explicit = sanitize_market(explicit_config_key)
    if safe_explicit is not None:
        return safe_explicit
    for candidate in ("us", "hk"):
        try:
            if (runtime_root / f"config.{candidate}.json").is_file():
                return candidate
        except OSError:
            continue
    return None


def _matches_config_key(raw_market: Any, config_key: Optional[str]) -> bool:
    if config_key is None:
        return True
    safe_m = sanitize_market(raw_market)
    if safe_m is None:
        return True
    return safe_m == config_key


def _status_readback_cmd(
    *,
    market: Optional[str],
    include_service_status: bool = False,
) -> str:
    if market in {"us", "hk"}:
        if include_service_status:
            return f"./om status --config-key {market} --include-service-status --json"
        return f"./om status --config-key {market} --json"
    return "./om quality status --json"


def _quality_readback_cmd(*, account: Optional[str], market: Optional[str]) -> str:
    parts = ["./om", "quality", "status"]
    if account:
        parts.extend(["--account", account])
    if market in {"us", "hk"}:
        parts.extend(["--market", market])
    parts.append("--json")
    return " ".join(parts)


def _receipt_readback_cmd(
    *,
    error_code: str,
    account: Optional[str],
    market: Optional[str],
) -> str:
    if error_code == "TRADE_RECEIPT_UNCONFIRMED" and account and market in {"us", "hk"}:
        return f"./om receipts read --type trade --config-key {market} --account {account} --json"
    if error_code == "NOTIFICATION_DELIVERY_UNCONFIRMED" and account and market in {"us", "hk"}:
        return (
            f"./om receipts read --type scheduled --config-key {market} "
            f"--account {account} --market {market.upper()} --json"
        )
    return _status_readback_cmd(market=market)


def _system_alert_summary(
    *,
    unit_category: str,
    error_code: str,
    market: Optional[str],
    account: Optional[str],
) -> str:
    scope_parts: list[str] = []
    if market:
        scope_parts.append(f"market {market.upper()}")
    if account:
        scope_parts.append(f"account {account}")
    scope_suffix = f" ({', '.join(scope_parts)})" if scope_parts else ""
    label = {
        "tick": "Scheduled tick failure",
        "trade_intake": "Trade intake listener failure",
        "opend": "OpenD runtime failure",
        "service": "Background service failure",
    }.get(unit_category, "Background runtime failure")
    return f"{label}: {error_code}{scope_suffix}."


def _collect_system_alert_incidents(
    *,
    shared_state_dir: Path,
    runtime_root: Path,
    config_key: Optional[str],
) -> tuple[
    list[IncidentCandidate],
    set[tuple[str, str]],
    set[str],
    set[str],
    bool,
]:
    """Collect active status=='failed' incidents from output_shared/state/system_alerts.json (S1)."""
    path = shared_state_dir / "system_alerts.json"
    status, payload, mtime_utc = _read_json_readonly(path, follow_symlinks=False)
    covered_tick_keys: set[tuple[str, str]] = set()
    covered_tick_markets: set[str] = set()
    covered_listener_accounts: set[str] = set()
    covered_opend_phone_verify = False

    if status == "missing":
        return [], covered_tick_keys, covered_tick_markets, covered_listener_accounts, covered_opend_phone_verify
    if status != "ok" or payload is None:
        anchor = mtime_utc or _EPOCH_UTC
        rb_market = resolve_readback_market(None, explicit_config_key=config_key, runtime_root=runtime_root)
        return (
            [
                IncidentCandidate(
                    category="system_alerts",
                    error_code="SYSTEM_ALERT_STATE_UNREADABLE",
                    scope_key="state:system_alerts",
                    severity="high",
                    occurred_at_utc=anchor,
                    first_seen_at_utc=anchor,
                    source="system_alerts",
                    account=None,
                    summary="System alert state file is unreadable or malformed.",
                    suggested_readback_cmd=_status_readback_cmd(market=rb_market),
                )
            ],
            covered_tick_keys,
            covered_tick_markets,
            covered_listener_accounts,
            covered_opend_phone_verify,
        )

    file_anchor = mtime_utc or _EPOCH_UTC
    candidates: list[IncidentCandidate] = []
    for entry in payload.values():
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("status") or "").strip().lower() != "failed":
            continue
        raw_market = entry.get("market")
        if not _matches_config_key(raw_market, config_key):
            continue

        raw_unit = str(entry.get("unit") or "").strip()
        unit_category = normalize_unit_category(raw_unit)
        safe_market = sanitize_market(raw_market)
        safe_account = sanitize_account(entry.get("account"))
        safe_stage = sanitize_stage(entry.get("stage"))
        raw_failure_code = sanitize_error_code(entry.get("failure_code"), fallback="RUNTIME_FAULT")

        effective_code = raw_failure_code
        raw_login_state = str(entry.get("opend_login_state") or "").strip().upper()
        if unit_category == "opend" and raw_failure_code in _OPEND_FAMILY_CODES:
            if raw_login_state.startswith("OPEND_") and raw_login_state != "OPEND_UNKNOWN":
                promoted = sanitize_error_code(raw_login_state, fallback=raw_failure_code)
                if promoted.startswith("OPEND_"):
                    effective_code = promoted

        # Track coverage for cross-source deduplication (S2, S3, S4).
        # Exclude notification/receipt/recovery delivery meta-signals from suppressing
        # tick execution (RT-OM-005) or listener heartbeat (RT-OM-002) incidents.
        is_delivery_meta = effective_code in {
            "NOTIFICATION_DELIVERY_UNCONFIRMED",
            "TRADE_RECEIPT_UNCONFIRMED",
            "SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED",
        } or safe_stage in {"delivery", "receipt_delivery", "recovery_delivery"}
        if unit_category == "tick" and safe_market is not None and not is_delivery_meta:
            covered_tick_keys.add((safe_market, effective_code))
            covered_tick_keys.add((safe_market, raw_failure_code))
            covered_tick_markets.add(safe_market)
        if unit_category == "trade_intake" and safe_account is not None and not is_delivery_meta:
            covered_listener_accounts.add(safe_account)
        if effective_code == "OPEND_NEEDS_PHONE_VERIFY":
            covered_opend_phone_verify = True
        elif raw_failure_code == "OPEND_LOGIN_ACTION_REQUIRED" and raw_login_state in {
            "",
            "UNKNOWN",
            "OPEND_NEEDS_PHONE_VERIFY",
        }:
            covered_opend_phone_verify = True

        # Anchor occurred_at to reserved_at (never last_attempt_at) to prevent 600s retry spam.
        reserved_at = normalize_timestamp_to_utc(entry.get("reserved_at"))
        first_error_at = normalize_timestamp_to_utc(entry.get("first_error_at"))
        occurred_at = reserved_at or first_error_at or file_anchor
        first_seen_at = first_error_at or reserved_at or file_anchor
        if first_seen_at > occurred_at:
            first_seen_at = occurred_at

        rb_market = resolve_readback_market(safe_market, explicit_config_key=config_key, runtime_root=runtime_root)
        if effective_code in {
            "TRADE_RECEIPT_UNCONFIRMED",
            "NOTIFICATION_DELIVERY_UNCONFIRMED",
            "SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED",
        }:
            readback_cmd = _receipt_readback_cmd(
                error_code=effective_code,
                account=safe_account,
                market=rb_market,
            )
        elif effective_code == "SERVICE_TERMINAL_FAILURE":
            readback_cmd = _status_readback_cmd(market=rb_market, include_service_status=True)
        elif unit_category == "trade_intake":
            readback_cmd = _quality_readback_cmd(account=safe_account, market=safe_market)
        else:
            readback_cmd = _status_readback_cmd(market=rb_market)

        scope_key = (
            f"unit:{unit_category}:market:{safe_market or 'all'}:"
            f"account:{safe_account or 'all'}:stage:{safe_stage}"
        )
        candidates.append(
            IncidentCandidate(
                category=unit_category,
                error_code=effective_code,
                scope_key=scope_key,
                severity=_severity_for_code(effective_code),
                occurred_at_utc=occurred_at,
                first_seen_at_utc=first_seen_at,
                source="system_alerts",
                account=safe_account,
                summary=_system_alert_summary(
                    unit_category=unit_category,
                    error_code=effective_code,
                    market=safe_market,
                    account=safe_account,
                ),
                suggested_readback_cmd=readback_cmd,
            )
        )

    return (
        candidates,
        covered_tick_keys,
        covered_tick_markets,
        covered_listener_accounts,
        covered_opend_phone_verify,
    )


def _collect_tick_cron_incidents(
    *,
    shared_state_dir: Path,
    runtime_root: Path,
    config_key: Optional[str],
    covered_tick_keys: set[tuple[str, str]],
) -> tuple[list[IncidentCandidate], set[str]]:
    """Collect tick_cron_last_result.{us|hk}.current.json fallback failures (S2)."""
    markets = (config_key,) if config_key in {"us", "hk"} else ("us", "hk")
    candidates: list[IncidentCandidate] = []
    s2_markets: set[str] = set()

    for market in markets:
        path = shared_state_dir / "current" / f"tick_cron_last_result.{market}.current.json"
        status, payload, mtime_utc = _read_json_readonly(path, follow_symlinks=False)
        if status != "ok" or payload is None:
            continue
        run_status = str(payload.get("status") or "").strip().lower()
        if run_status not in {"failed", "evidence_incomplete"}:
            continue

        fallback_code = "TICK_EVIDENCE_INCOMPLETE" if run_status == "evidence_incomplete" else "TICK_EXEC_FAILED"
        effective_code = sanitize_error_code(payload.get("error_code"), fallback=fallback_code)
        s2_markets.add(market)
        if (market, effective_code) in covered_tick_keys:
            continue

        raw_accounts = payload.get("accounts")
        safe_account: Optional[str] = None
        if isinstance(raw_accounts, list):
            sanitized = [acc for acc in (sanitize_account(item) for item in raw_accounts) if acc is not None]
            if len(sanitized) == 1:
                safe_account = sanitized[0]

        event_at = normalize_timestamp_to_utc(payload.get("event_at_utc")) or mtime_utc or _EPOCH_UTC
        day_anchor = utc_day_start(event_at)
        stage = sanitize_stage(payload.get("stage"))
        rb_market = resolve_readback_market(market, explicit_config_key=config_key, runtime_root=runtime_root)
        scope_key = f"unit:tick:market:{market}:account:{safe_account or 'all'}:stage:{stage}"

        candidates.append(
            IncidentCandidate(
                category="tick",
                error_code=effective_code,
                scope_key=scope_key,
                severity=_severity_for_code(effective_code),
                occurred_at_utc=day_anchor,
                first_seen_at_utc=day_anchor,
                source="tick_cron",
                account=safe_account,
                summary=_system_alert_summary(
                    unit_category="tick",
                    error_code=effective_code,
                    market=market,
                    account=safe_account,
                ),
                suggested_readback_cmd=_status_readback_cmd(market=rb_market),
            )
        )

    return candidates, s2_markets


def _collect_opend_pending_incidents(
    *,
    shared_state_dir: Path,
    runtime_root: Path,
    config_key: Optional[str],
    covered_opend_phone_verify: bool,
) -> list[IncidentCandidate]:
    """Collect opend_phone_verify_pending.json fallback fault without reading raw detail (S3)."""
    if covered_opend_phone_verify:
        return []
    path = shared_state_dir / "opend_phone_verify_pending.json"
    status, payload, mtime_utc = _read_json_readonly(path, follow_symlinks=False)
    if status != "ok" or payload is None:
        return []
    if payload.get("pending") is not True:
        return []

    detected_at = normalize_timestamp_to_utc(payload.get("detected_at_utc")) or mtime_utc or _EPOCH_UTC
    rb_market = resolve_readback_market(None, explicit_config_key=config_key, runtime_root=runtime_root)
    return [
        IncidentCandidate(
            category="opend",
            error_code="OPEND_NEEDS_PHONE_VERIFY",
            scope_key="unit:opend:market:all:account:all:stage:phone_verify",
            severity="critical",
            occurred_at_utc=detected_at,
            first_seen_at_utc=detected_at,
            source="opend_guard",
            account=None,
            summary="OpenD runtime failure: OPEND_NEEDS_PHONE_VERIFY.",
            suggested_readback_cmd=_status_readback_cmd(market=rb_market),
        )
    ]


def _quality_source_for_check(check_id: str, dataset_id: str) -> str:
    if check_id.startswith("RT-OM-"):
        return "quality_runtime"
    if check_id.startswith("OM-POS-") or dataset_id == "om.option_positions":
        return "quality_positions"
    if check_id.startswith("OM-LED-") or dataset_id == "om.ledger_projection":
        return "quality_ledger"
    if check_id.startswith("OM-INT-") or dataset_id == "om.trade_intake":
        return "quality_intake"
    if check_id.startswith("OM-LCY-") or dataset_id.startswith("om.lifecycle"):
        return "quality_lifecycle"
    if check_id == "DQ-OM-SCAN-001":
        return "quality_scan"
    return "quality_runtime"


def _quality_summary(
    *,
    check_id: str,
    error_code: str,
    market: Optional[str],
    account: Optional[str],
) -> str:
    scope_parts: list[str] = []
    if market:
        scope_parts.append(f"market {market.upper()}")
    if account:
        scope_parts.append(f"account {account}")
    scope_suffix = f" ({', '.join(scope_parts)})" if scope_parts else ""
    label = {
        "RT-OM-001": "Background service inactive",
        "RT-OM-002": "Trade intake listener heartbeat stale",
        "RT-OM-003": "Background timer inactive",
        "RT-OM-005": "Scheduled tick quality check failed",
        "OM-POS-002": "Option position reconciliation fault",
        "OM-LED-001": "Ledger projection replay fault",
        "OM-LED-002": "Ledger conservation conflict",
        "OM-INT-001": "Trade intake backlog overdue",
        "OM-INT-002": "Trade intake unresolved rows detected",
        "OM-INT-003": "Broker deal missing local ledger event",
        "OM-LCY-001": "Lifecycle settlement evidence overdue",
        "OM-LCY-CURRENT-001": "Current lifecycle quality blocked",
        "DQ-OM-SCAN-001": "Scan evidence unavailability rate critical",
    }.get(check_id, "Quality check failed")
    return f"{label}: {error_code}{scope_suffix}."


def _collect_quality_pass_index(
    payload: Mapping[str, Any],
    *,
    default_observed: datetime,
) -> dict[tuple[str, Optional[str], Optional[str]], tuple[datetime, str]]:
    """Index passing checks in status.v1.json by (check_id, market, account) -> (observed_at, reason_code)."""
    passes: dict[tuple[str, Optional[str], Optional[str]], tuple[datetime, str]] = {}

    def _record(check: Any, fallback_scope: Mapping[str, Any]) -> None:
        if not isinstance(check, Mapping):
            return
        if str(check.get("status") or "").strip().lower() != "pass":
            return
        check_id = str(check.get("check_id") or "").strip()
        if not check_id:
            return
        scope = check.get("scope") if isinstance(check.get("scope"), Mapping) else {}
        market = sanitize_market(scope.get("market") or fallback_scope.get("market"))
        account = sanitize_account(scope.get("account") or fallback_scope.get("account"))
        observed = normalize_timestamp_to_utc(check.get("observed_at_utc")) or default_observed
        reason = sanitize_error_code(check.get("reason_code"), fallback="PASS")
        key = (check_id, market, account)
        prev = passes.get(key)
        if prev is None or observed > prev[0]:
            passes[key] = (observed, reason)

    runtime = payload.get("runtime") if isinstance(payload.get("runtime"), Mapping) else {}
    for chk in runtime.get("checks") or []:
        _record(chk, {})
    for ds in payload.get("datasets") or []:
        if not isinstance(ds, Mapping):
            continue
        ds_scope = ds.get("scope") if isinstance(ds.get("scope"), Mapping) else {}
        for chk in ds.get("checks") or []:
            _record(chk, ds_scope)
    return passes


def _extract_quality_candidates_from_payload(
    *,
    payload: Mapping[str, Any],
    file_mtime: datetime,
    runtime_root: Path,
    config_key: Optional[str],
    control_mismatches: Mapping[str, Any],
    covered_tick_markets: set[str],
    covered_listener_accounts: set[str],
    suppress_passes: Optional[Mapping[tuple[str, Optional[str], Optional[str]], tuple[datetime, str]]] = None,
) -> tuple[list[tuple[tuple[str, Optional[str], Optional[str]], datetime, IncidentCandidate]], Optional[datetime]]:
    payload_observed = normalize_timestamp_to_utc(payload.get("observed_at_utc")) or file_mtime
    candidates: list[tuple[tuple[str, Optional[str], Optional[str]], datetime, IncidentCandidate]] = []
    latest_ledger_fail_ts: Optional[datetime] = None

    def _is_suppressed_by_newer_status(
        check_id: str,
        market: Optional[str],
        account: Optional[str],
        check_observed: datetime,
    ) -> bool:
        if suppress_passes is None:
            return False
        pass_entry = suppress_passes.get((check_id, market, account))
        if pass_entry is None:
            return False
        pass_observed, pass_reason = pass_entry
        if pass_observed < check_observed:
            return False
        # P1-3: hot-path LEDGER_CURRENT_PROJECTION_TRUSTED must NEVER suppress full-replay OM-LED-001 failure.
        if check_id == "OM-LED-001":
            return pass_reason == "LEDGER_REPLAY_MATCHED"
        return True

    # 1. Runtime checks (status == "fail" only).
    runtime = payload.get("runtime") if isinstance(payload.get("runtime"), Mapping) else {}
    for chk in runtime.get("checks") or []:
        if not isinstance(chk, Mapping):
            continue
        if str(chk.get("status") or "").strip().lower() != "fail":
            continue
        check_id = str(chk.get("check_id") or "").strip()
        if check_id not in {"RT-OM-001", "RT-OM-002", "RT-OM-003", "RT-OM-005"}:
            continue
        scope = chk.get("scope") if isinstance(chk.get("scope"), Mapping) else {}
        raw_market = scope.get("market")
        if not _matches_config_key(raw_market, config_key):
            continue
        safe_market = sanitize_market(raw_market)
        safe_account = sanitize_account(scope.get("account"))
        error_code = sanitize_error_code(chk.get("reason_code"), fallback="RUNTIME_FAULT")
        check_observed = normalize_timestamp_to_utc(chk.get("observed_at_utc")) or payload_observed

        if _is_suppressed_by_newer_status(check_id, safe_market, safe_account, check_observed):
            continue
        if check_id == "RT-OM-002" and safe_account is not None and safe_account in covered_listener_accounts:
            continue
        if check_id == "RT-OM-005" and safe_market is not None and safe_market in covered_tick_markets:
            continue

        day_anchor = utc_day_start(check_observed)
        rb_market = resolve_readback_market(safe_market, explicit_config_key=config_key, runtime_root=runtime_root)
        if check_id in {"RT-OM-001", "RT-OM-003"}:
            readback_cmd = _status_readback_cmd(market=rb_market, include_service_status=True)
        elif check_id == "RT-OM-002":
            readback_cmd = _quality_readback_cmd(account=safe_account, market=safe_market)
        else:
            readback_cmd = _status_readback_cmd(market=rb_market)

        scope_key = f"check:{check_id.lower()}:market:{safe_market or 'all'}:account:{safe_account or 'all'}"
        candidates.append((
            (check_id, safe_market, safe_account),
            check_observed,
            IncidentCandidate(
                category="quality",
                error_code=error_code,
                scope_key=scope_key,
                severity=_severity_for_code(error_code),
                occurred_at_utc=day_anchor,
                first_seen_at_utc=day_anchor,
                source="quality_runtime",
                account=safe_account,
                summary=_quality_summary(
                    check_id=check_id,
                    error_code=error_code,
                    market=safe_market,
                    account=safe_account,
                ),
                suggested_readback_cmd=readback_cmd,
            ),
        ))

    # 2. Dataset checks.
    for ds in payload.get("datasets") or []:
        if not isinstance(ds, Mapping):
            continue
        dataset_id = str(ds.get("dataset_id") or "").strip()
        ds_scope = ds.get("scope") if isinstance(ds.get("scope"), Mapping) else {}
        ds_extensions = ds.get("extensions") if isinstance(ds.get("extensions"), Mapping) else {}
        convergence = (
            ds_extensions.get("convergence")
            if isinstance(ds_extensions.get("convergence"), Mapping)
            else {}
        )

        for chk in ds.get("checks") or []:
            if not isinstance(chk, Mapping):
                continue
            check_id = str(chk.get("check_id") or "").strip()
            if not check_id or check_id in _EXCLUDED_QUALITY_CHECKS:
                continue
            chk_status = str(chk.get("status") or "").strip().lower()
            raw_reason = str(chk.get("reason_code") or "").strip().upper()
            if raw_reason in _EXCLUDED_QUALITY_REASONS:
                continue

            # P1-2: explicit status=="unknown" exemption for OM-POS-002 POSITION_IDENTITY_INCOMPLETE only.
            is_identity_incomplete_exemption = (
                check_id == "OM-POS-002"
                and chk_status == "unknown"
                and raw_reason == "POSITION_IDENTITY_INCOMPLETE"
            )
            if chk_status != "fail" and not is_identity_incomplete_exemption:
                continue

            # Exclude non-blocking warning-severity fails except forward-compatible DQ-OM-SCAN-001.
            chk_severity = str(chk.get("severity") or "").strip().lower()
            if chk_status == "fail" and chk_severity == "warning" and check_id != "DQ-OM-SCAN-001":
                continue

            chk_scope = chk.get("scope") if isinstance(chk.get("scope"), Mapping) else {}
            raw_market = chk_scope.get("market") or ds_scope.get("market")
            if not _matches_config_key(raw_market, config_key):
                continue
            safe_market = sanitize_market(raw_market)
            safe_account = sanitize_account(chk_scope.get("account") or ds_scope.get("account"))
            error_code = sanitize_error_code(raw_reason, fallback="QUALITY_CHECK_FAILED")
            check_observed = normalize_timestamp_to_utc(chk.get("observed_at_utc")) or payload_observed

            if _is_suppressed_by_newer_status(check_id, safe_market, safe_account, check_observed):
                continue

            if check_id in {"OM-LED-001", "OM-LED-002"}:
                if latest_ledger_fail_ts is None or check_observed > latest_ledger_fail_ts:
                    latest_ledger_fail_ts = check_observed

            # P1-2 anti-spam anchor: ONLY POSITION_DIVERGENCE_PERSISTENT (non-contract_terms_drift) uses first_seen_at_utc.
            if (
                check_id == "OM-POS-002"
                and error_code == "POSITION_DIVERGENCE_PERSISTENT"
                and str(convergence.get("kind") or "").strip().lower() != "contract_terms_drift"
            ):
                first_seen_raw = convergence.get("first_seen_at_utc")
                if not first_seen_raw and safe_market and safe_account:
                    ctrl_entry = control_mismatches.get(f"{safe_market}:{safe_account}")
                    if isinstance(ctrl_entry, Mapping) and str(ctrl_entry.get("kind") or "").strip().lower() != "contract_terms_drift":
                        first_seen_raw = ctrl_entry.get("first_seen_at_utc")
                anchor = normalize_timestamp_to_utc(first_seen_raw) or utc_day_start(check_observed)
            else:
                anchor = utc_day_start(check_observed)

            # P1-3: scope_key deliberately excludes run_id (e.g. for DQ-OM-SCAN-001) to prevent per-run spam.
            scope_key = f"check:{check_id.lower()}:market:{safe_market or 'all'}:account:{safe_account or 'all'}"
            candidates.append((
                (check_id, safe_market, safe_account),
                check_observed,
                IncidentCandidate(
                    category="quality",
                    error_code=error_code,
                    scope_key=scope_key,
                    severity=_severity_for_code(error_code),
                    occurred_at_utc=anchor,
                    first_seen_at_utc=anchor,
                    source=_quality_source_for_check(check_id, dataset_id),
                    account=safe_account,
                    summary=_quality_summary(
                        check_id=check_id,
                        error_code=error_code,
                        market=safe_market,
                        account=safe_account,
                    ),
                    suggested_readback_cmd=_quality_readback_cmd(
                        account=safe_account,
                        market=safe_market,
                    ),
                ),
            ))

    return candidates, latest_ledger_fail_ts


def _collect_quality_incidents(
    *,
    shared_state_dir: Path,
    runtime_root: Path,
    config_key: Optional[str],
    covered_tick_markets: set[str],
    covered_listener_accounts: set[str],
) -> tuple[list[IncidentCandidate], Optional[datetime], Optional[str], bool]:
    """Collect validated quality/reconciliation faults from status.v1.json & integrity_status.v1.json (S4)."""
    quality_dir = shared_state_dir / "quality"
    status_path = quality_dir / "status.v1.json"
    integrity_path = quality_dir / "integrity_status.v1.json"
    control_path = quality_dir / "control_state.v1.json"

    ctrl_status, ctrl_payload, _ctrl_mtime = _read_json_readonly(control_path, follow_symlinks=False)
    control_mismatches: Mapping[str, Any] = {}
    if ctrl_status == "ok" and isinstance(ctrl_payload, Mapping):
        raw_mm = ctrl_payload.get("position_mismatches")
        if isinstance(raw_mm, Mapping):
            control_mismatches = raw_mm

    candidates: list[IncidentCandidate] = []
    status_extracted: list[tuple[tuple[str, Optional[str], Optional[str]], datetime, IncidentCandidate]] = []
    integrity_extracted: list[tuple[tuple[str, Optional[str], Optional[str]], datetime, IncidentCandidate]] = []
    latest_ledger_fail_ts: Optional[datetime] = None
    producer_instance_id: Optional[str] = None
    status_passes: dict[tuple[str, Optional[str], Optional[str]], tuple[datetime, str]] = {}

    s_status, s_raw, s_mtime = _read_json_readonly(status_path, follow_symlinks=False)
    if s_status == "unreadable":
        anchor = s_mtime or _EPOCH_UTC
        candidates.append(
            IncidentCandidate(
                category="quality",
                error_code="QUALITY_ARTIFACT_UNREADABLE",
                scope_key="artifact:quality_status",
                severity="high",
                occurred_at_utc=anchor,
                first_seen_at_utc=anchor,
                source="quality_runtime",
                account=None,
                summary="Quality status artifact is unreadable or malformed.",
                suggested_readback_cmd="./om quality status --json",
            )
        )
    elif s_status == "ok" and s_raw is not None:
        validated = validated_quality_status(s_raw)
        if validated is None:
            anchor = s_mtime or _EPOCH_UTC
            candidates.append(
                IncidentCandidate(
                    category="quality",
                    error_code="QUALITY_ARTIFACT_UNREADABLE",
                    scope_key="artifact:quality_status",
                    severity="high",
                    occurred_at_utc=anchor,
                    first_seen_at_utc=anchor,
                    source="quality_runtime",
                    account=None,
                    summary="Quality status artifact failed schema validation.",
                    suggested_readback_cmd="./om quality status --json",
                )
            )
        else:
            producer = validated.get("producer")
            if isinstance(producer, Mapping):
                producer_instance_id = sanitize_instance_id(producer.get("instance_id"))
            file_mtime = s_mtime or _EPOCH_UTC
            s_obs = normalize_timestamp_to_utc(validated.get("observed_at_utc")) or file_mtime
            status_passes = _collect_quality_pass_index(validated, default_observed=s_obs)
            status_extracted, s_ledger_ts = _extract_quality_candidates_from_payload(
                payload=validated,
                file_mtime=file_mtime,
                runtime_root=runtime_root,
                config_key=config_key,
                control_mismatches=control_mismatches,
                covered_tick_markets=covered_tick_markets,
                covered_listener_accounts=covered_listener_accounts,
                suppress_passes=None,
            )
            if s_ledger_ts is not None:
                latest_ledger_fail_ts = s_ledger_ts

    i_status, i_raw, i_mtime = _read_json_readonly(integrity_path, follow_symlinks=False)
    integrity_exists = False
    if i_status == "unreadable":
        anchor = i_mtime or _EPOCH_UTC
        candidates.append(
            IncidentCandidate(
                category="quality",
                error_code="QUALITY_ARTIFACT_UNREADABLE",
                scope_key="artifact:quality_integrity_status",
                severity="high",
                occurred_at_utc=anchor,
                first_seen_at_utc=anchor,
                source="quality_runtime",
                account=None,
                summary="Quality integrity status artifact is unreadable or malformed.",
                suggested_readback_cmd="./om quality status --json",
            )
        )
    elif i_status == "ok" and i_raw is not None:
        validated_integrity = validated_quality_status(i_raw)
        if validated_integrity is None:
            anchor = i_mtime or _EPOCH_UTC
            candidates.append(
                IncidentCandidate(
                    category="quality",
                    error_code="QUALITY_ARTIFACT_UNREADABLE",
                    scope_key="artifact:quality_integrity_status",
                    severity="high",
                    occurred_at_utc=anchor,
                    first_seen_at_utc=anchor,
                    source="quality_runtime",
                    account=None,
                    summary="Quality integrity status artifact failed schema validation.",
                    suggested_readback_cmd="./om quality status --json",
                )
            )
        else:
            integrity_exists = True
            integrity_extracted, i_ledger_ts = _extract_quality_candidates_from_payload(
                payload=validated_integrity,
                file_mtime=i_mtime or _EPOCH_UTC,
                runtime_root=runtime_root,
                config_key=config_key,
                control_mismatches=control_mismatches,
                covered_tick_markets=covered_tick_markets,
                covered_listener_accounts=covered_listener_accounts,
                suppress_passes=status_passes,
            )
            if i_ledger_ts is not None and (
                latest_ledger_fail_ts is None or i_ledger_ts > latest_ledger_fail_ts
            ):
                latest_ledger_fail_ts = i_ledger_ts

    # P1-1: Deduplicate shared checks across status.v1.json and integrity_status.v1.json
    # by keeping only the newer snapshot (preferring status.v1.json on tie), so shared
    # checks never double-count to occurrence_count=2 or leak stale first_seen_at.
    status_max_obs: dict[tuple[str, Optional[str], Optional[str]], datetime] = {}
    for key, obs, _cand in status_extracted:
        prev = status_max_obs.get(key)
        if prev is None or obs > prev:
            status_max_obs[key] = obs
    integrity_max_obs: dict[tuple[str, Optional[str], Optional[str]], datetime] = {}
    for key, obs, _cand in integrity_extracted:
        prev = integrity_max_obs.get(key)
        if prev is None or obs > prev:
            integrity_max_obs[key] = obs

    for key, _obs, cand in status_extracted:
        i_obs = integrity_max_obs.get(key)
        if i_obs is not None and i_obs > status_max_obs[key]:
            continue
        candidates.append(cand)
    for key, _obs, cand in integrity_extracted:
        s_obs_for_key = status_max_obs.get(key)
        if s_obs_for_key is not None and s_obs_for_key >= integrity_max_obs[key]:
            continue
        candidates.append(cand)

    return candidates, latest_ledger_fail_ts, producer_instance_id, integrity_exists


def _collect_projection_verify_incidents(
    *,
    shared_state_dir: Path,
    runtime_root: Path,
    config_key: Optional[str],
    latest_ledger_quality_fail_ts: Optional[datetime],
    integrity_artifact_exists: bool,
) -> list[IncidentCandidate]:
    """Collect failed ledger projection_verify.latest.json report (S5)."""
    path = shared_state_dir / "option_positions" / "current" / "projection_verify.latest.json"
    status, payload, mtime_utc = _read_json_readonly(path, follow_symlinks=False)
    if status != "ok" or payload is None:
        return []
    if payload.get("ok") is not False:
        return []

    generated_at = normalize_timestamp_to_utc(payload.get("generated_at_utc")) or mtime_utc or _EPOCH_UTC
    if latest_ledger_quality_fail_ts is not None and latest_ledger_quality_fail_ts >= generated_at:
        return []

    day_anchor = utc_day_start(generated_at)
    rb_market = resolve_readback_market(None, explicit_config_key=config_key, runtime_root=runtime_root)
    if rb_market in {"us", "hk"}:
        readback_cmd = _status_readback_cmd(market=rb_market)
    elif integrity_artifact_exists:
        readback_cmd = "./om quality integrity-status --json"
    else:
        readback_cmd = "./om quality status --json"

    return [
        IncidentCandidate(
            category="ledger",
            error_code="LEDGER_PROJECTION_VERIFY_FAILED",
            scope_key="ledger:projection_verify",
            severity="critical",
            occurred_at_utc=day_anchor,
            first_seen_at_utc=day_anchor,
            source="projection_verify",
            account=None,
            summary="Ledger projection verification failed against stored trade events.",
            suggested_readback_cmd=readback_cmd,
        )
    ]


def _is_sqlite_busy_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_sqlite_ro_wal_fallback_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "unable to open database file" in msg or "readonly" in msg


def _run_sqlite_readonly_query(
    path: Path,
    query_fn: Callable[[sqlite3.Connection], _T],
    *,
    follow_symlinks: bool = False,
) -> tuple[str, Optional[_T], Optional[datetime]]:
    """Run a strictly read-only SQLite query with full open+query immutable=1 fallback."""
    try:
        if not follow_symlinks:
            linfo = os.lstat(path)
            mtime_utc = datetime.fromtimestamp(linfo.st_mtime, tz=UTC)
            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                return "corrupt", None, mtime_utc
        else:
            info = path.stat()
            mtime_utc = datetime.fromtimestamp(info.st_mtime, tz=UTC)
            if not stat.S_ISREG(info.st_mode):
                return "corrupt", None, mtime_utc
    except (FileNotFoundError, NotADirectoryError):
        return "missing", None, None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return "missing", None, None
        return "corrupt", None, _lstat_mtime_utc(path)

    resolved = path.resolve()
    base_uri = resolved.as_uri()

    def _execute(uri: str) -> _T:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return query_fn(conn)
        finally:
            conn.close()

    try:
        return "ok", _execute(f"{base_uri}?mode=ro"), mtime_utc
    except sqlite3.OperationalError as exc:
        if _is_sqlite_busy_error(exc):
            return "busy", None, mtime_utc
        if not _is_sqlite_ro_wal_fallback_error(exc):
            return "corrupt", None, mtime_utc
        try:
            return "ok", _execute(f"{base_uri}?mode=ro&immutable=1"), mtime_utc
        except sqlite3.OperationalError as fallback_exc:
            if _is_sqlite_busy_error(fallback_exc):
                return "busy", None, mtime_utc
            return "corrupt", None, mtime_utc
        except sqlite3.DatabaseError:
            return "corrupt", None, mtime_utc
    except sqlite3.DatabaseError:
        return "corrupt", None, mtime_utc


def _probe_ledger_sqlite(conn: sqlite3.Connection) -> bool:
    conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
    return True


def _query_trade_inbox_faults(
    conn: sqlite3.Connection,
) -> list[tuple[str, str, int, Any, Any]]:
    """Query aggregated terminal/blocking trade_inbox rows without touching payload_json or last_error."""
    table_row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trade_inbox'"
    ).fetchone()
    if table_row is None:
        return []

    columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(trade_inbox)").fetchall()}
    required = {"source", "status", "attempt_count", "received_at_ms", "updated_at_ms"}
    if not required.issubset(columns):
        return []

    has_result_json = "result_json" in columns
    if has_result_json:
        exhausted_predicate = (
            "attempt_count >= 20 AND ("
            "status = 'pending' OR ("
            "result_json IS NOT NULL AND json_valid(result_json) "
            "AND json_extract(result_json, '$.receipt_kind') = 'manual_required'"
            "))"
        )
    else:
        exhausted_predicate = "attempt_count >= 20 AND status = 'pending'"

    queries = (
        (
            "TRADE_INBOX_IDENTITY_NEEDS_REVIEW",
            """
            SELECT source, COUNT(*) AS cnt, MIN(received_at_ms) AS first_ms, MAX(updated_at_ms) AS last_ms
            FROM trade_inbox
            WHERE status = 'identity_needs_review'
            GROUP BY source
            """,
        ),
        (
            "TRADE_INBOX_CONFLICT",
            """
            SELECT source, COUNT(*) AS cnt, MIN(received_at_ms) AS first_ms, MAX(updated_at_ms) AS last_ms
            FROM trade_inbox
            WHERE status = 'conflict'
            GROUP BY source
            """,
        ),
        (
            "TRADE_INBOX_RETRY_EXHAUSTED",
            f"""
            SELECT source, COUNT(*) AS cnt, MIN(received_at_ms) AS first_ms, MAX(updated_at_ms) AS last_ms
            FROM trade_inbox
            WHERE {exhausted_predicate}
            GROUP BY source
            """,
        ),
    )
    results: list[tuple[str, str, int, Any, Any]] = []
    for error_code, sql in queries:
        for row in conn.execute(sql).fetchall():
            cnt = int(row["cnt"] or 0)
            if cnt <= 0:
                continue
            results.append((error_code, str(row["source"] or ""), cnt, row["first_ms"], row["last_ms"]))
    return results


def _collect_sqlite_incidents(
    *,
    ledger_db_path: Path,
    inbox_db_path: Path,
    runtime_root: Path,
    config_key: Optional[str],
    warnings: list[str],
    follow_symlinks: bool = False,
) -> list[IncidentCandidate]:
    """Probe ledger SQLite readability and collect aggregated trade_inbox faults (S6)."""
    candidates: list[IncidentCandidate] = []
    rb_market = resolve_readback_market(None, explicit_config_key=config_key, runtime_root=runtime_root)
    readback_cmd = _status_readback_cmd(market=rb_market)

    ledger_status, _ledger_ok, ledger_mtime = _run_sqlite_readonly_query(
        ledger_db_path,
        _probe_ledger_sqlite,
        follow_symlinks=follow_symlinks,
    )
    if ledger_status == "busy":
        warnings.append("sqlite_read_busy:ledger")
    elif ledger_status == "corrupt":
        anchor = ledger_mtime or _EPOCH_UTC
        candidates.append(
            IncidentCandidate(
                category="ledger",
                error_code="LEDGER_DB_UNREADABLE",
                scope_key="db:option_positions",
                severity="critical",
                occurred_at_utc=anchor,
                first_seen_at_utc=anchor,
                source="ledger_db",
                account=None,
                summary="Option positions ledger SQLite database is unreadable or corrupted.",
                suggested_readback_cmd=readback_cmd,
            )
        )

    inbox_status, inbox_rows, inbox_mtime = _run_sqlite_readonly_query(
        inbox_db_path,
        _query_trade_inbox_faults,
        follow_symlinks=follow_symlinks,
    )
    if inbox_status == "busy":
        warnings.append("sqlite_read_busy:trade_inbox")
    elif inbox_status == "corrupt":
        anchor = inbox_mtime or _EPOCH_UTC
        candidates.append(
            IncidentCandidate(
                category="trade_intake",
                error_code="TRADE_INBOX_DB_UNREADABLE",
                scope_key="db:trade_inbox",
                severity="high",
                occurred_at_utc=anchor,
                first_seen_at_utc=anchor,
                source="trade_inbox",
                account=None,
                summary="Trade intake inbox SQLite database is unreadable or corrupted.",
                suggested_readback_cmd=readback_cmd,
            )
        )
    elif inbox_status == "ok" and inbox_rows:
        file_anchor = inbox_mtime or _EPOCH_UTC
        summary_label = {
            "TRADE_INBOX_IDENTITY_NEEDS_REVIEW": "Trade inbox rows quarantined pending identity review",
            "TRADE_INBOX_CONFLICT": "Trade inbox rows marked with broker conflict",
            "TRADE_INBOX_RETRY_EXHAUSTED": "Trade inbox rows exhausted retry budget",
        }
        for error_code, raw_source, count, first_ms, last_ms in inbox_rows:
            safe_source = sanitize_trade_inbox_source(raw_source)
            first_seen = timestamp_ms_to_utc(first_ms) or file_anchor
            occurred_at = timestamp_ms_to_utc(last_ms) or first_seen
            if first_seen > occurred_at:
                first_seen = occurred_at
            label = summary_label.get(error_code, "Trade inbox fault detected")
            candidates.append(
                IncidentCandidate(
                    category="trade_intake",
                    error_code=error_code,
                    scope_key=f"trade_inbox:source:{safe_source}",
                    severity=_severity_for_code(error_code),
                    occurred_at_utc=occurred_at,
                    first_seen_at_utc=first_seen,
                    source="trade_inbox",
                    account=None,
                    summary=f"{label} (source {safe_source}).",
                    suggested_readback_cmd=readback_cmd,
                    occurrence_count=count,
                )
            )

    return candidates


def _resolve_instance(
    *,
    explicit_instance: Optional[str],
    producer_instance_id: Optional[str],
) -> str:
    if explicit_instance is not None:
        safe = sanitize_instance_id(explicit_instance)
        if safe is None:
            raise AgentToolError(
                code="INPUT_ERROR",
                message="--instance must match ^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$",
            )
        return safe
    for env_key in ("OM_INSTANCE_ID", "OM_QUALITY_INSTANCE_ID"):
        env_val = sanitize_instance_id(os.environ.get(env_key))
        if env_val is not None:
            return env_val
    if producer_instance_id is not None:
        return producer_instance_id
    return DEFAULT_INSTANCE_ID


def list_incidents(
    *,
    repo_root: Path,
    runtime_root: str | Path | None = None,
    config_key: Optional[str] = None,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    profile_path: str | Path | None = None,
    instance: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = DEFAULT_INCIDENTS_LIMIT,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Collect, deduplicate, redact, and incrementally slice OM runtime fault incidents."""
    # P2-2: Fail-fast input validation before any disk or SQLite I/O.
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_INCIDENTS_LIMIT):
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"--limit must be an integer between 1 and {MAX_INCIDENTS_LIMIT}",
        )
    if instance is not None and sanitize_instance_id(instance) is None:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="--instance must match ^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$",
        )
    if since is not None:
        decode_cursor(since)
    safe_config_key: Optional[str] = None
    if config_key is not None:
        safe_config_key = sanitize_market(config_key)
        if safe_config_key is None:
            raise AgentToolError(code="INPUT_ERROR", message="--config-key must be us or hk")

    explicit_db = db_path is not None and bool(str(db_path).strip())
    paths = _resolve_incident_paths(
        repo_root=repo_root,
        runtime_root=runtime_root,
        config_path=config_path,
        db_path=db_path,
        profile_path=profile_path,
    )
    warnings: list[str] = []

    (
        s1_candidates,
        covered_tick_keys,
        s1_tick_markets,
        covered_listener_accounts,
        covered_opend_phone_verify,
    ) = _collect_system_alert_incidents(
        shared_state_dir=paths.shared_state_dir,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
    )
    s2_candidates, s2_tick_markets = _collect_tick_cron_incidents(
        shared_state_dir=paths.shared_state_dir,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        covered_tick_keys=covered_tick_keys,
    )
    s3_candidates = _collect_opend_pending_incidents(
        shared_state_dir=paths.shared_state_dir,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        covered_opend_phone_verify=covered_opend_phone_verify,
    )
    (
        s4_candidates,
        latest_ledger_quality_fail_ts,
        producer_instance_id,
        integrity_artifact_exists,
    ) = _collect_quality_incidents(
        shared_state_dir=paths.shared_state_dir,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        covered_tick_markets=s1_tick_markets | s2_tick_markets,
        covered_listener_accounts=covered_listener_accounts,
    )
    s5_candidates = _collect_projection_verify_incidents(
        shared_state_dir=paths.shared_state_dir,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        latest_ledger_quality_fail_ts=latest_ledger_quality_fail_ts,
        integrity_artifact_exists=integrity_artifact_exists,
    )
    s6_candidates = _collect_sqlite_incidents(
        ledger_db_path=paths.ledger_db_path,
        inbox_db_path=paths.inbox_db_path,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        warnings=warnings,
        follow_symlinks=explicit_db,
    )

    resolved_instance = _resolve_instance(
        explicit_instance=instance,
        producer_instance_id=producer_instance_id,
    )
    all_candidates = [
        *s1_candidates,
        *s2_candidates,
        *s3_candidates,
        *s4_candidates,
        *s5_candidates,
        *s6_candidates,
    ]
    data = aggregate_and_slice_incidents(
        all_candidates,
        instance=resolved_instance,
        since_cursor=since,
        limit=limit,
    )
    return data, warnings, {"read_only": True}


def format_incidents_text(data: Mapping[str, Any]) -> str:
    """Format an om.incidents.v1 payload as concise human-readable text."""
    lines = [
        f"options-monitor incidents ({data.get('instance') or DEFAULT_INSTANCE_ID})",
        f"count={int(data.get('count') or 0)} has_more={bool(data.get('has_more'))}",
        f"next_cursor={data.get('next_cursor') or ''}",
    ]
    incidents = data.get("incidents") if isinstance(data.get("incidents"), list) else []
    if not incidents:
        lines.append("no active incidents")
        return "\n".join(lines) + "\n"
    for item in incidents:
        if not isinstance(item, Mapping):
            continue
        acct = item.get("account") or "-"
        lines.append(
            f"- [{item.get('severity')}] {item.get('error_code')} "
            f"source={item.get('source')} account={acct} "
            f"count={item.get('occurrence_count')} occurred_at={item.get('occurred_at')}"
        )
        lines.append(f"  summary: {item.get('summary')}")
        lines.append(f"  readback: {item.get('suggested_readback_cmd')}")
    return "\n".join(lines) + "\n"


__all__ = [
    "MAX_STATE_FILE_BYTES",
    "format_incidents_text",
    "list_incidents",
    "resolve_readback_market",
]
