"""Strictly read-only, zero-write runtime fault incident collector for Options Monitor."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Any, Callable, Mapping, Optional, Sequence, TypeVar

from domain.domain.incidents import (
    DEFAULT_INCIDENTS_LIMIT,
    DEFAULT_INSTANCE_ID,
    IncidentCandidate,
    LONG_DIGITS_RE,
    MAX_INCIDENTS_LIMIT,
    aggregate_and_slice_incidents,
    contains_sensitive_token,
    decode_cursor,
    normalize_timestamp_to_utc,
    normalize_unit_category,
    sanitize_account,
    sanitize_app_version,
    sanitize_error_code,
    sanitize_error_reason,
    sanitize_instance_id,
    sanitize_market,
    sanitize_reason_token,
    sanitize_stage,
    sanitize_trade_inbox_source,
    sanitize_unit_name,
    timestamp_ms_to_utc,
    utc_day_start,
)
from src.application.agent_tool_contracts import AgentToolError
from src.application.platform_profile import current_platform_profile
from src.application.quality.model import validated_quality_status
from src.application.release_target import VERSION_RE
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
    "TIMER_FAILED",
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

_SAFE_READBACK_PATH_RE = re.compile(r"^/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_SENSITIVE_PATH_SEGMENT_RE = re.compile(
    r"(?:^|[._-])(?:sk|gh[pousr]|xox[baprs]|akia|aiza|cli|ou|oc|secret|secrets|token|tokens|"
    r"password|passwd|pwd|credential|credentials|private[_-]?key|api[_-]?key|apikey|bearer|futu)(?:$|[._-])"
    r"|(?:sk-[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9]{6,}|ou_[A-Za-z0-9]{6,}|oc_[A-Za-z0-9]{6,})",
    re.IGNORECASE,
)
_READBACK_LOCATOR_REDACTED_WARNING = (
    "readback_locator_redacted: locator path contains sensitive or unsafe characters; "
    "substitute your explicit --profile-path/--runtime-root/--config-path/--shared-state-dir "
    "before running suggested_readback_cmd"
)
_READBACK_CUSTOM_SHARED_STATE_WARNING = (
    "readback_custom_shared_state_unsupported: quality CLI reads <runtime_root>/output_shared/state; "
    "custom external shared_state_dir cannot be passed directly to om quality"
)


@dataclass(frozen=True)
class _ReadbackLocator:
    runtime_root: Optional[Path] = None
    profile_path: Optional[Path] = None
    config_path: Optional[Path] = None
    config_path_market: Optional[str] = None
    shared_state_dir: Optional[Path] = None
    profile_config_paths: tuple[tuple[str, Path], ...] = ()
    profile_relative_config_markets: frozenset[str] = frozenset()
    custom_shared_state_dir: bool = False


_EMPTY_LOCATOR = _ReadbackLocator()


@dataclass(frozen=True)
class _IncidentPaths:
    runtime_root: Path
    shared_state_dir: Path
    ledger_db_path: Path
    inbox_db_path: Path
    locator: _ReadbackLocator = _EMPTY_LOCATOR
    runtime_root_source: str = "repo_default"
    profile_source: Optional[str] = None
    profile_markets: tuple[str, ...] = ()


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


def _append_unique_warning(warnings: Optional[list[str]], message: str) -> None:
    if warnings is not None and message not in warnings:
        warnings.append(message)


def _read_app_version(repo_root: Path) -> Optional[str]:
    """Read the current OM version strictly read-only from repo VERSION file."""
    version_path = (repo_root / "VERSION").resolve()
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(version_path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 128:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(129)
        if len(raw) > 128:
            return None
        text = raw.decode("utf-8").strip()
        if VERSION_RE.match(text):
            return sanitize_app_version(text)
    except (OSError, UnicodeError, ValueError):
        pass
    finally:
        if fd >= 0:
            os.close(fd)
    return None


def _extract_profile_markets(profile: Mapping[str, Any]) -> tuple[str, ...]:
    found: list[str] = []
    raw_markets = profile.get("markets")
    if isinstance(raw_markets, list):
        for item in raw_markets:
            safe = sanitize_market(item)
            if safe and safe not in found:
                found.append(safe)
    config_paths = profile.get("config_paths")
    if isinstance(config_paths, Mapping):
        for key in ("us", "hk"):
            if key in config_paths and key not in found:
                found.append(key)
    return tuple(found)


def _extract_profile_config_paths(
    profile: Mapping[str, Any],
    *,
    anchor: Path,
) -> tuple[tuple[tuple[str, Path], ...], frozenset[str]]:
    config_paths = profile.get("config_paths")
    if not isinstance(config_paths, Mapping):
        return (), frozenset()
    resolved_pairs: list[tuple[str, Path]] = []
    relative_markets: set[str] = set()
    for key in ("us", "hk"):
        raw = config_paths.get(key)
        raw_text = str(raw).strip() if raw is not None else ""
        if raw_text and not Path(raw_text).expanduser().is_absolute():
            relative_markets.add(key)
        resolved = _resolve_relative_to(raw, anchor=anchor)
        if resolved is not None:
            resolved_pairs.append((key, resolved))
    return tuple(resolved_pairs), frozenset(relative_markets)


def _extract_profile_dirs(
    resolved_profile: Path,
    profile: Mapping[str, Any],
    *,
    repo_root: Path,
) -> tuple[Path, Path, bool, tuple[str, ...], tuple[tuple[str, Path], ...], frozenset[str]]:
    profile_anchor = resolved_profile.resolve().parent
    base_anchor = repo_root.resolve()
    paths_section = profile.get("paths") if isinstance(profile.get("paths"), dict) else {}
    # Resolve relative shared_state_dir against repo_root to match `om status` (_resolve_under_base).
    profile_shared_state = _resolve_relative_to(
        paths_section.get("shared_state_dir") or profile.get("shared_state_dir"),
        anchor=base_anchor,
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
    shared_state_dir = profile_shared_state or (profile_runtime_root / "output_shared" / "state").resolve()
    cfg_paths, rel_cfg_markets = _extract_profile_config_paths(profile, anchor=profile_anchor)
    return (
        profile_runtime_root,
        shared_state_dir,
        profile_shared_state is not None,
        _extract_profile_markets(profile),
        cfg_paths,
        rel_cfg_markets,
    )


def _try_load_runtime_service_profile(
    runtime_root: Path,
    *,
    repo_root: Path,
) -> tuple[str, Path, Optional[Path], tuple[str, ...], tuple[tuple[str, Path], ...], frozenset[str]]:
    """Probe <runtime_root>/service.profile.json read-only (consistent with `om status`)."""
    profile_path = runtime_root / "service.profile.json"
    status, data, _mtime = _read_json_readonly(profile_path, follow_symlinks=False)
    if status != "ok" or data is None:
        return status, profile_path, None, (), (), frozenset()
    profile_anchor = profile_path.resolve().parent
    base_anchor = repo_root.resolve()
    paths_section = data.get("paths") if isinstance(data.get("paths"), dict) else {}
    # Resolve relative shared_state_dir against repo_root to match `om status` (_resolve_under_base).
    profile_shared_state = _resolve_relative_to(
        paths_section.get("shared_state_dir") or data.get("shared_state_dir"),
        anchor=base_anchor,
    )
    cfg_paths, rel_cfg_markets = _extract_profile_config_paths(data, anchor=profile_anchor)
    return (
        "ok",
        profile_path,
        profile_shared_state,
        _extract_profile_markets(data),
        cfg_paths,
        rel_cfg_markets,
    )


def _has_any_incident_state_artifact(shared_state_dir: Path) -> bool:
    """Strictly read-only check whether any known incident state file exists under shared_state_dir."""
    rel_candidates = (
        Path("system_alerts.json"),
        Path("opend_phone_verify_pending.json"),
        Path("current") / "tick_cron_last_result.us.current.json",
        Path("current") / "tick_cron_last_result.hk.current.json",
        Path("quality") / "status.v1.json",
        Path("quality") / "integrity_status.v1.json",
        Path("option_positions") / "current" / "projection_verify.latest.json",
        Path("option_positions.sqlite3"),
        Path("option_positions.sqlite3.trade_intake_inbox.sqlite3"),
    )
    for rel in rel_candidates:
        try:
            os.lstat(shared_state_dir / rel)
            return True
        except OSError:
            continue
    return False


def _infer_config_path_market(path: Path) -> Optional[str]:
    name = path.name.lower()
    if name == "config.us.json":
        return "us"
    if name == "config.hk.json":
        return "hk"
    status, data, _mtime = _read_json_readonly(path, follow_symlinks=True)
    if status == "ok" and isinstance(data, Mapping):
        direct = sanitize_market(data.get("market"))
        if direct is not None:
            return direct
        generated = data.get("_generated")
        if isinstance(generated, Mapping):
            gen_market = sanitize_market(generated.get("market"))
            if gen_market is not None:
                return gen_market
    return None


def _is_custom_shared_state_dir(*, runtime_root: Path, shared_state_dir: Path) -> bool:
    default_state = (runtime_root / "output_shared" / "state").resolve()
    return shared_state_dir.resolve() != default_state


def _resolve_incident_paths(
    *,
    repo_root: Path,
    runtime_root: str | Path | None = None,
    config_path: str | Path | None = None,
    db_path: str | Path | None = None,
    profile_path: str | Path | None = None,
    allow_default_profile_probe: bool = True,
    warnings: Optional[list[str]] = None,
) -> _IncidentPaths:
    explicit_root = str(runtime_root).strip() if runtime_root is not None and str(runtime_root).strip() else None
    explicit_profile = str(profile_path).strip() if profile_path is not None and str(profile_path).strip() else None
    explicit_config = str(config_path).strip() if config_path is not None and str(config_path).strip() else None
    explicit_db = db_path is not None and bool(str(db_path).strip())

    # Validate explicit --profile-path eagerly even when --runtime-root also overrides it.
    loaded_explicit_profile: Optional[tuple[Path, dict[str, Any]]] = None
    if explicit_profile:
        loaded_explicit_profile = _load_explicit_profile(explicit_profile, repo_root=repo_root)

    # Resolve explicit --config-path upfront so combining it with --runtime-root or --profile-path
    # preserves the custom config path in readback commands for matching markets.
    resolved_explicit_config: Optional[Path] = None
    resolved_explicit_config_market: Optional[str] = None
    if explicit_config:
        cfg_candidate = Path(explicit_config).expanduser()
        resolved_explicit_config = (
            cfg_candidate.resolve() if cfg_candidate.is_absolute() else (repo_root / cfg_candidate).resolve()
        )
        resolved_explicit_config_market = _infer_config_path_market(resolved_explicit_config)

    repo_default_shared_state = (repo_root.resolve() / "output_shared" / "state").resolve()

    def _status_shared_state_locator(
        resolved_state_dir: Path,
        *,
        profile_passed_with_shared_state: bool,
    ) -> Optional[Path]:
        if profile_passed_with_shared_state:
            return None
        if resolved_state_dir.resolve() == repo_default_shared_state:
            return None
        return resolved_state_dir.resolve()

    profile_source: Optional[str] = None
    profile_markets: tuple[str, ...] = ()
    profile_config_paths: tuple[tuple[str, Path], ...] = ()
    profile_rel_cfg_markets: frozenset[str] = frozenset()
    locator = _EMPTY_LOCATOR

    if explicit_root:
        resolved_runtime_root = Path(explicit_root).expanduser().resolve()
        (
            rt_prof_status,
            _rt_prof_path,
            rt_prof_shared,
            rt_prof_markets,
            rt_prof_cfg_paths,
            rt_prof_rel_cfg_markets,
        ) = _try_load_runtime_service_profile(resolved_runtime_root, repo_root=repo_root)
        if rt_prof_status == "ok":
            shared_state_dir = rt_prof_shared or (resolved_runtime_root / "output_shared" / "state").resolve()
            profile_source = "runtime_service_profile"
            profile_markets = rt_prof_markets
            profile_config_paths = rt_prof_cfg_paths
            profile_rel_cfg_markets = rt_prof_rel_cfg_markets
        else:
            if rt_prof_status == "unreadable":
                _append_unique_warning(
                    warnings,
                    "runtime_service_profile_unreadable: service.profile.json under runtime root is unreadable or malformed; pass --profile-path explicitly",
                )
            shared_state_dir = (resolved_runtime_root / "output_shared" / "state").resolve()
        locator = _ReadbackLocator(
            runtime_root=resolved_runtime_root,
            config_path=resolved_explicit_config,
            config_path_market=resolved_explicit_config_market,
            shared_state_dir=_status_shared_state_locator(
                shared_state_dir, profile_passed_with_shared_state=False
            ),
            profile_config_paths=profile_config_paths,
            profile_relative_config_markets=profile_rel_cfg_markets,
            custom_shared_state_dir=_is_custom_shared_state_dir(
                runtime_root=resolved_runtime_root, shared_state_dir=shared_state_dir
            ),
        )
        runtime_root_source = "argument"
    elif loaded_explicit_profile is not None:
        resolved_profile, profile = loaded_explicit_profile
        (
            resolved_runtime_root,
            shared_state_dir,
            profile_has_shared_state,
            profile_markets,
            profile_config_paths,
            profile_rel_cfg_markets,
        ) = _extract_profile_dirs(resolved_profile, profile, repo_root=repo_root)
        locator = _ReadbackLocator(
            runtime_root=resolved_runtime_root,
            profile_path=resolved_profile,
            config_path=resolved_explicit_config,
            config_path_market=resolved_explicit_config_market,
            shared_state_dir=_status_shared_state_locator(
                shared_state_dir, profile_passed_with_shared_state=profile_has_shared_state
            ),
            profile_config_paths=profile_config_paths,
            profile_relative_config_markets=profile_rel_cfg_markets,
            custom_shared_state_dir=_is_custom_shared_state_dir(
                runtime_root=resolved_runtime_root, shared_state_dir=shared_state_dir
            ),
        )
        runtime_root_source = "profile_path"
        profile_source = "explicit_profile"
    elif resolved_explicit_config is not None:
        cfg = resolved_explicit_config
        resolved_runtime_root = cfg.parent
        (
            rt_prof_status,
            _rt_prof_path,
            rt_prof_shared,
            rt_prof_markets,
            rt_prof_cfg_paths,
            rt_prof_rel_cfg_markets,
        ) = _try_load_runtime_service_profile(resolved_runtime_root, repo_root=repo_root)
        if rt_prof_status == "ok":
            shared_state_dir = rt_prof_shared or (resolved_runtime_root / "output_shared" / "state").resolve()
            profile_source = "runtime_service_profile"
            profile_markets = rt_prof_markets
            profile_config_paths = rt_prof_cfg_paths
            profile_rel_cfg_markets = rt_prof_rel_cfg_markets
        else:
            if rt_prof_status == "unreadable":
                _append_unique_warning(
                    warnings,
                    "runtime_service_profile_unreadable: service.profile.json under runtime root is unreadable or malformed; pass --profile-path explicitly",
                )
            shared_state_dir = (resolved_runtime_root / "output_shared" / "state").resolve()
        locator = _ReadbackLocator(
            runtime_root=resolved_runtime_root,
            config_path=cfg,
            config_path_market=resolved_explicit_config_market,
            shared_state_dir=_status_shared_state_locator(
                shared_state_dir, profile_passed_with_shared_state=False
            ),
            profile_config_paths=profile_config_paths,
            profile_relative_config_markets=profile_rel_cfg_markets,
            custom_shared_state_dir=_is_custom_shared_state_dir(
                runtime_root=resolved_runtime_root, shared_state_dir=shared_state_dir
            ),
        )
        runtime_root_source = "config_path"
    else:
        resolution = resolve_runtime_root(repo_root=repo_root)
        resolved_runtime_root = resolution.runtime_root
        runtime_root_source = resolution.source
        shared_state_dir = (resolved_runtime_root / "output_shared" / "state").resolve()

        # In isolation mode (--no-local-env-file), NEVER implicitly read repo_root/service.profile.json
        # to redirect to external state; emit an explicit path-free warning if one is present.
        if runtime_root_source == "repo_default" and not allow_default_profile_probe:
            repo_profile_candidate = resolved_runtime_root / "service.profile.json"
            try:
                os.lstat(repo_profile_candidate)
                _append_unique_warning(
                    warnings,
                    "repo_service_profile_skipped: isolation mode skipped implicit service.profile.json; pass --profile-path or --runtime-root explicitly",
                )
            except OSError:
                pass
        else:
            (
                rt_prof_status,
                _rt_prof_path,
                rt_prof_shared,
                rt_prof_markets,
                rt_prof_cfg_paths,
                rt_prof_rel_cfg_markets,
            ) = _try_load_runtime_service_profile(resolved_runtime_root, repo_root=repo_root)
            if rt_prof_status == "ok":
                shared_state_dir = rt_prof_shared or shared_state_dir
                profile_source = "runtime_service_profile"
                profile_markets = rt_prof_markets
                profile_config_paths = rt_prof_cfg_paths
                profile_rel_cfg_markets = rt_prof_rel_cfg_markets
            elif rt_prof_status == "unreadable":
                _append_unique_warning(
                    warnings,
                    "runtime_service_profile_unreadable: service.profile.json under runtime root is unreadable or malformed; pass --profile-path explicitly",
                )

        # Eliminate silent count=0 on production hosts when invoked from a release checkout
        # without --profile-path / --runtime-root / OM_RUNTIME_ROOT: distinguish missing vs empty/ambiguous.
        if runtime_root_source == "repo_default" and profile_source is None and not explicit_db:
            platform_root = current_platform_profile().default_runtime_root
            platform_profile = platform_root / "service.profile.json"
            if not shared_state_dir.exists():
                if allow_default_profile_probe:
                    p_status, p_data, _p_mtime = _read_json_readonly(platform_profile, follow_symlinks=False)
                    if p_status == "ok" and p_data is not None:
                        (
                            resolved_runtime_root,
                            shared_state_dir,
                            p_has_shared_state,
                            profile_markets,
                            profile_config_paths,
                            profile_rel_cfg_markets,
                        ) = _extract_profile_dirs(platform_profile, p_data, repo_root=repo_root)
                        locator = _ReadbackLocator(
                            runtime_root=resolved_runtime_root,
                            profile_path=platform_profile,
                            shared_state_dir=_status_shared_state_locator(
                                shared_state_dir, profile_passed_with_shared_state=p_has_shared_state
                            ),
                            profile_config_paths=profile_config_paths,
                            profile_relative_config_markets=profile_rel_cfg_markets,
                            custom_shared_state_dir=_is_custom_shared_state_dir(
                                runtime_root=resolved_runtime_root, shared_state_dir=shared_state_dir
                            ),
                        )
                        runtime_root_source = "default_service_profile"
                        profile_source = "default_service_profile"
                    elif p_status == "unreadable":
                        _append_unique_warning(
                            warnings,
                            "default_service_profile_unreadable: pass --profile-path or --runtime-root explicitly",
                        )
                    elif (platform_root / "output_shared" / "state").is_dir():
                        _append_unique_warning(
                            warnings,
                            "default_runtime_state_detected: pass --runtime-root or --profile-path explicitly",
                        )
            elif not _has_any_incident_state_artifact(shared_state_dir):
                # Do not silently switch away from an existing repo state dir, nor return silent count=0 warnings=[].
                platform_has_profile_or_state = False
                if allow_default_profile_probe:
                    try:
                        os.lstat(platform_profile)
                        platform_has_profile_or_state = True
                    except OSError:
                        platform_has_profile_or_state = (platform_root / "output_shared" / "state").is_dir()
                if platform_has_profile_or_state:
                    _append_unique_warning(
                        warnings,
                        "runtime_state_source_ambiguous: repo state directory is empty while platform service profile or state exists; pass --profile-path or --runtime-root explicitly",
                    )
                else:
                    _append_unique_warning(
                        warnings,
                        "shared_state_dir_empty: repo default state directory has no incident artifacts; pass --profile-path or --runtime-root explicitly",
                    )

        fallback_shared_locator = _status_shared_state_locator(
            shared_state_dir, profile_passed_with_shared_state=False
        )
        if locator == _EMPTY_LOCATOR and (
            profile_config_paths
            or fallback_shared_locator is not None
            or _is_custom_shared_state_dir(runtime_root=resolved_runtime_root, shared_state_dir=shared_state_dir)
        ):
            locator = _ReadbackLocator(
                shared_state_dir=fallback_shared_locator,
                profile_config_paths=profile_config_paths,
                profile_relative_config_markets=profile_rel_cfg_markets,
                custom_shared_state_dir=_is_custom_shared_state_dir(
                    runtime_root=resolved_runtime_root, shared_state_dir=shared_state_dir
                ),
            )

    if not explicit_db:
        if not shared_state_dir.exists():
            _append_unique_warning(
                warnings,
                "shared_state_dir_missing: runtime state directory not found; pass --profile-path or --runtime-root explicitly",
            )
        elif profile_source is None and not _has_any_incident_state_artifact(shared_state_dir):
            # P2-1: Explicit --runtime-root / --config-path / env with an empty state dir and no profile
            # also surfaces an explicit path-free warning instead of silent count=0, warnings=[].
            if not any(
                w.startswith(("runtime_state_source_ambiguous:", "shared_state_dir_empty:"))
                for w in (warnings or ())
            ):
                _append_unique_warning(
                    warnings,
                    "shared_state_dir_empty: runtime state directory has no incident artifacts; verify --runtime-root or --profile-path",
                )

    if explicit_db:
        ledger_db = Path(str(db_path)).expanduser()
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
        locator=locator,
        runtime_root_source=runtime_root_source,
        profile_source=profile_source,
        profile_markets=profile_markets,
    )


def resolve_readback_market(
    event_market: Optional[str],
    *,
    explicit_config_key: Optional[str],
    runtime_root: Path,
    profile_markets: tuple[str, ...] = (),
    preferred_market: Optional[str] = None,
) -> Optional[str]:
    """Deterministically select a valid us/hk market for readback commands without writing."""
    safe_event = sanitize_market(event_market)
    if safe_event is not None:
        return safe_event
    safe_explicit = sanitize_market(explicit_config_key)
    if safe_explicit is not None:
        return safe_explicit
    safe_preferred = sanitize_market(preferred_market)
    if safe_preferred is not None:
        return safe_preferred
    for candidate in ("us", "hk"):
        try:
            if (runtime_root / f"config.{candidate}.json").is_file():
                return candidate
        except OSError:
            continue
    for candidate in ("us", "hk"):
        if candidate in profile_markets:
            return candidate
    return None


def _matches_config_key(raw_market: Any, config_key: Optional[str]) -> bool:
    if config_key is None:
        return True
    safe_m = sanitize_market(raw_market)
    if safe_m is None:
        return True
    return safe_m == config_key


def _is_safe_readback_path(path: Path) -> bool:
    """Strictly allow only controlled POSIX paths without spaces, metacharacters, PII, or secret/opaque tokens."""
    text = str(path)
    if not text or not _SAFE_READBACK_PATH_RE.fullmatch(text):
        return False
    if LONG_DIGITS_RE.search(text) is not None:
        return False
    for segment in text.split("/")[1:]:
        if segment in {".", ".."}:
            return False
        if _SENSITIVE_PATH_SEGMENT_RE.search(segment) is not None:
            return False
        if contains_sensitive_token(segment):
            return False
    return True


def _format_locator_path(
    path: Optional[Path],
    *,
    placeholder: str,
    warnings: Optional[list[str]] = None,
) -> Optional[str]:
    if path is None:
        return None
    if _is_safe_readback_path(path):
        return str(path)
    _append_unique_warning(warnings, _READBACK_LOCATOR_REDACTED_WARNING)
    return placeholder


def _leading_runtime_root_prefix(
    locator: _ReadbackLocator,
    *,
    warnings: Optional[list[str]] = None,
) -> list[str]:
    val = _format_locator_path(locator.runtime_root, placeholder="<runtime-root>", warnings=warnings)
    return ["--runtime-root", val] if val else []


def _status_readback_cmd(
    *,
    market: Optional[str],
    include_service_status: bool = False,
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    warnings: Optional[list[str]] = None,
) -> str:
    if market in {"us", "hk"}:
        prefix = _leading_runtime_root_prefix(locator, warnings=warnings)
        profile_val = _format_locator_path(locator.profile_path, placeholder="<profile-path>", warnings=warnings)
        config_val = (
            _format_locator_path(locator.config_path, placeholder="<config-path>", warnings=warnings)
            if locator.config_path is not None
            and (locator.config_path_market is None or locator.config_path_market == market)
            else None
        )
        profile_cfg_map = dict(locator.profile_config_paths)
        profile_cfg = profile_cfg_map.get(market)
        profile_cfg_val: Optional[str] = None
        if config_val is None and profile_cfg is not None:
            default_cfg = (locator.runtime_root / f"config.{market}.json").resolve() if locator.runtime_root else None
            is_non_default = default_cfg is None or profile_cfg.resolve() != default_cfg
            is_relative_origin = market in locator.profile_relative_config_markets
            if is_non_default or is_relative_origin:
                profile_cfg_val = _format_locator_path(profile_cfg, placeholder="<config-path>", warnings=warnings)
        effective_cfg_val = config_val or profile_cfg_val

        shared_state_val = _format_locator_path(
            locator.shared_state_dir, placeholder="<shared-state-dir>", warnings=warnings
        )

        parts = ["./om", *prefix, "status", "--config-key", market]
        if effective_cfg_val:
            parts.extend(["--config-path", effective_cfg_val])
        if shared_state_val:
            parts.extend(["--shared-state-dir", shared_state_val])
        if include_service_status:
            parts.append("--include-service-status")
        if profile_val:
            parts.extend(["--profile-path", profile_val])
        parts.append("--json")
        return " ".join(parts)
    return _quality_readback_cmd(account=None, market=None, locator=locator, warnings=warnings)


def _quality_readback_cmd(
    *,
    account: Optional[str],
    market: Optional[str],
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    warnings: Optional[list[str]] = None,
) -> str:
    if locator.custom_shared_state_dir:
        _append_unique_warning(warnings, _READBACK_CUSTOM_SHARED_STATE_WARNING)
        parts = ["./om", "--runtime-root", "<shared-state-runtime-root>", "quality", "status"]
    else:
        parts = ["./om", *_leading_runtime_root_prefix(locator, warnings=warnings), "quality", "status"]
    if account:
        parts.extend(["--account", account])
    if market in {"us", "hk"}:
        parts.extend(["--market", market])
    parts.append("--json")
    return " ".join(parts)


def _quality_integrity_readback_cmd(
    *,
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    warnings: Optional[list[str]] = None,
) -> str:
    if locator.custom_shared_state_dir:
        _append_unique_warning(warnings, _READBACK_CUSTOM_SHARED_STATE_WARNING)
        return "./om --runtime-root <shared-state-runtime-root> quality integrity-status --json"
    parts = ["./om", *_leading_runtime_root_prefix(locator, warnings=warnings), "quality", "integrity-status", "--json"]
    return " ".join(parts)


def _receipt_readback_cmd(
    *,
    error_code: str,
    account: Optional[str],
    market: Optional[str],
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    warnings: Optional[list[str]] = None,
) -> str:
    explicit_cfg_matches = (
        locator.config_path is not None
        and (locator.config_path_market is None or locator.config_path_market == market)
    )
    profile_cfg_map = dict(locator.profile_config_paths)
    profile_cfg = profile_cfg_map.get(market) if market in {"us", "hk"} else None
    if error_code == "TRADE_RECEIPT_UNCONFIRMED" and account and market in {"us", "hk"}:
        prefix = _leading_runtime_root_prefix(locator, warnings=warnings)
        parts = ["./om", *prefix, "receipts", "read", "--type", "trade", "--config-key", market]
        if explicit_cfg_matches:
            cfg_val = _format_locator_path(locator.config_path, placeholder="<config-path>", warnings=warnings)
            if cfg_val:
                parts.extend(["--config-path", cfg_val])
        elif profile_cfg is not None:
            cfg_val = _format_locator_path(profile_cfg, placeholder="<config-path>", warnings=warnings)
            if cfg_val:
                parts.extend(["--config-path", cfg_val])
        parts.extend(["--account", account, "--json"])
        return " ".join(parts)
    if error_code == "NOTIFICATION_DELIVERY_UNCONFIRMED" and account and market in {"us", "hk"}:
        prefix = _leading_runtime_root_prefix(locator, warnings=warnings)
        parts = ["./om", *prefix, "receipts", "read", "--type", "scheduled", "--config-key", market]
        if explicit_cfg_matches:
            cfg_val = _format_locator_path(locator.config_path, placeholder="<config-path>", warnings=warnings)
            if cfg_val:
                parts.extend(["--config-path", cfg_val])
        elif profile_cfg is not None:
            cfg_val = _format_locator_path(profile_cfg, placeholder="<config-path>", warnings=warnings)
            if cfg_val:
                parts.extend(["--config-path", cfg_val])
        parts.extend(["--account", account, "--market", market.upper(), "--json"])
        return " ".join(parts)
    return _status_readback_cmd(market=market, locator=locator, warnings=warnings)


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


def _system_alert_error_reason(
    entry: Mapping[str, Any],
    *,
    safe_unit: Optional[str],
    safe_stage: str,
    effective_code: str,
) -> Optional[str]:
    """Project strictly controlled diagnostic fields only; never echo arbitrary free text."""
    parts: list[str] = []
    if safe_unit:
        parts.append(f"unit={safe_unit}")
    if safe_stage != "unknown":
        parts.append(f"stage={safe_stage}")
    raw_rc = entry.get("rc")
    if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc != 0:
        parts.append(f"rc={raw_rc}")
    raw_login = str(entry.get("opend_login_state") or "").strip().upper()
    if raw_login.startswith("OPEND_") and raw_login != "OPEND_UNKNOWN":
        safe_login = sanitize_error_code(raw_login, fallback="")
        if safe_login and safe_login != effective_code:
            parts.append(f"login_state={safe_login}")
    # Only accept strictly whitelisted machine reason tokens (e.g. 'TICK_EXEC_FAILED:child_exit',
    # 'notifications_disabled'); arbitrary free-text/JSON/URIs are dropped (return None).
    safe_reason_tok = sanitize_reason_token(entry.get("reason"))
    if safe_reason_tok:
        parts.append(f"reason={safe_reason_tok}")
    if not parts:
        return None
    return sanitize_error_reason("; ".join(parts))


def _tick_cron_error_reason(
    payload: Mapping[str, Any],
    *,
    safe_stage: str,
) -> Optional[str]:
    """Project strictly controlled tick_cron diagnostic fields only; drop arbitrary free text."""
    parts: list[str] = []
    if safe_stage != "unknown":
        parts.append(f"stage={safe_stage}")
    raw_rc = payload.get("rc")
    if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc != 0:
        parts.append(f"rc={raw_rc}")
    raw_incomplete = payload.get("incomplete")
    if isinstance(raw_incomplete, list):
        safe_incomplete = sorted(
            {
                tok
                for tok in (sanitize_stage(item, fallback="") for item in raw_incomplete)
                if tok
            }
        )
        if safe_incomplete:
            parts.append(f"incomplete={','.join(safe_incomplete)}")
    safe_reason_tok = sanitize_reason_token(payload.get("reason"))
    if safe_reason_tok:
        parts.append(f"reason={safe_reason_tok}")
    if not parts:
        return None
    return sanitize_error_reason("; ".join(parts))


def _extract_safe_unit_list(observed: Mapping[str, Any], *keys: str) -> list[str]:
    units: set[str] = set()
    for key in keys:
        raw = observed.get(key)
        if isinstance(raw, list):
            for item in raw:
                safe = sanitize_unit_name(item)
                if safe:
                    units.add(safe)
        elif isinstance(raw, str):
            safe = sanitize_unit_name(raw)
            if safe:
                units.add(safe)
    return sorted(units)


def _quality_check_error_reason(
    check_id: str,
    chk: Mapping[str, Any],
    *,
    convergence: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Project strictly controlled structured quality diagnostics only; never echo raw message text."""
    observed = chk.get("observed") if isinstance(chk.get("observed"), Mapping) else {}
    if check_id == "RT-OM-001":
        parts: list[str] = []
        units = _extract_safe_unit_list(
            observed,
            "inactive_services",
            "failed_services",
            "inactive_units",
            "failed_units",
        )
        if units:
            parts.append(f"inactive_services={','.join(units)}")
        if observed.get("manual_review_required") is True:
            parts.append("manual_review_required=true")
        if parts:
            return sanitize_error_reason("; ".join(parts))
        return None
    if check_id == "RT-OM-003":
        failed = _extract_safe_unit_list(observed, "failed_timers", "failed_units")
        inactive = _extract_safe_unit_list(observed, "inactive_timers", "inactive_units")
        conflicts = _extract_safe_unit_list(observed, "intent_conflict_timers", "missing_expected_timers")
        parts: list[str] = []
        if failed:
            parts.append(f"failed_timers={','.join(failed)}")
        if inactive:
            parts.append(f"inactive_timers={','.join(inactive)}")
        if conflicts:
            parts.append(f"intent_conflict_timers={','.join(conflicts)}")
        if parts:
            return sanitize_error_reason("; ".join(parts))
        return None
    if check_id == "RT-OM-002":
        listener_status = sanitize_stage(observed.get("listener_status"), fallback="")
        if listener_status:
            return sanitize_error_reason(f"listener_status={listener_status}")
        return None
    if check_id == "RT-OM-005":
        tick_status = sanitize_stage(observed.get("status"), fallback="")
        return f"tick_status={tick_status}" if tick_status else None

    if isinstance(convergence, Mapping):
        kind = sanitize_stage(convergence.get("kind"), fallback="")
        if kind:
            return f"convergence_kind={kind}"
    return None


def _projection_verify_error_reason(payload: Mapping[str, Any]) -> Optional[str]:
    mode = sanitize_stage(payload.get("mode"), fallback="")
    if mode:
        return f"mode={mode}; projection_verify_mismatch"
    return "projection_verify_mismatch"


def _collect_system_alert_incidents(
    *,
    shared_state_dir: Path,
    runtime_root: Path,
    config_key: Optional[str],
    market_accounts: Optional[frozenset[str]] = None,
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    profile_markets: tuple[str, ...] = (),
    warnings: Optional[list[str]] = None,
) -> tuple[
    list[IncidentCandidate],
    set[tuple[str, str, Optional[str], str]],
    dict[tuple[str, str, Optional[str], str], datetime],
    set[str],
    set[str],
    bool,
    set[str],
]:
    """Collect active and resolved incidents from output_shared/state/system_alerts.json (S1).

    Resolved entries are always emitted to the domain layer so cross-source state
    arbitration (e.g. S1 recovery vs S2 failure) is identical regardless of
    `include_resolved`; filtering out final resolved incidents happens only after
    domain arbitration.
    """
    path = shared_state_dir / "system_alerts.json"
    status, payload, mtime_utc = _read_json_readonly(path, follow_symlinks=False)
    covered_tick_keys: set[tuple[str, str, Optional[str], str]] = set()
    resolved_tick_times: dict[tuple[str, str, Optional[str], str], datetime] = {}
    covered_tick_markets: set[str] = set()
    covered_listener_accounts: set[str] = set()
    covered_opend_phone_verify_global = False
    covered_opend_phone_verify_accounts: set[str] = set()

    if status == "missing":
        return (
            [],
            covered_tick_keys,
            resolved_tick_times,
            covered_tick_markets,
            covered_listener_accounts,
            covered_opend_phone_verify_global,
            covered_opend_phone_verify_accounts,
        )
    if status != "ok" or payload is None:
        anchor = mtime_utc or _EPOCH_UTC
        rb_market = resolve_readback_market(
            None,
            explicit_config_key=config_key,
            runtime_root=runtime_root,
            profile_markets=profile_markets,
            preferred_market=locator.config_path_market,
        )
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
                    suggested_readback_cmd=_status_readback_cmd(
                        market=rb_market,
                        locator=locator,
                        warnings=warnings,
                    ),
                    error_reason="system_alerts_state_unreadable",
                    state="active",
                    observed_at_utc=anchor,
                )
            ],
            covered_tick_keys,
            resolved_tick_times,
            covered_tick_markets,
            covered_listener_accounts,
            covered_opend_phone_verify_global,
            covered_opend_phone_verify_accounts,
        )

    file_anchor = mtime_utc or _EPOCH_UTC
    candidates: list[IncidentCandidate] = []
    for entry in payload.values():
        if not isinstance(entry, Mapping):
            continue
        raw_status = str(entry.get("status") or "").strip().lower()
        if raw_status == "failed":
            incident_state = "active"
        elif raw_status in {"recovered", "retired"}:
            incident_state = "resolved"
        else:
            continue
        raw_market = entry.get("market")
        if not _matches_config_key(raw_market, config_key):
            continue

        raw_unit = str(entry.get("unit") or "").strip()
        unit_category = normalize_unit_category(raw_unit)
        safe_unit = sanitize_unit_name(raw_unit)
        safe_market = sanitize_market(raw_market)
        safe_account = sanitize_account(entry.get("account"))
        if (
            unit_category == "opend"
            and safe_market is None
            and safe_account is not None
            and market_accounts is not None
            and safe_account not in market_accounts
        ):
            continue
        safe_stage = sanitize_stage(entry.get("stage"))
        raw_failure_code = sanitize_error_code(entry.get("failure_code"), fallback="RUNTIME_FAULT")

        effective_code = raw_failure_code
        raw_login_state = str(entry.get("opend_login_state") or "").strip().upper()
        if unit_category == "opend" and raw_failure_code in _OPEND_FAMILY_CODES:
            if raw_login_state.startswith("OPEND_") and raw_login_state != "OPEND_UNKNOWN":
                promoted = sanitize_error_code(raw_login_state, fallback=raw_failure_code)
                if promoted.startswith("OPEND_"):
                    effective_code = promoted

        is_delivery_meta = effective_code in {
            "NOTIFICATION_DELIVERY_UNCONFIRMED",
            "TRADE_RECEIPT_UNCONFIRMED",
            "SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED",
        } or safe_stage in {"delivery", "receipt_delivery", "recovery_delivery"}

        # Track coverage for cross-source deduplication (S2, S3, S4) only for active faults.
        # Exclude notification/receipt/recovery delivery meta-signals from suppressing
        # tick execution (RT-OM-005) or listener heartbeat (RT-OM-002) incidents.
        if incident_state == "active":
            if unit_category == "tick" and safe_market is not None and not is_delivery_meta:
                covered_tick_keys.add((safe_market, effective_code, safe_account, safe_stage))
                covered_tick_keys.add((safe_market, raw_failure_code, safe_account, safe_stage))
                covered_tick_markets.add(safe_market)
            if unit_category == "trade_intake" and safe_account is not None and not is_delivery_meta:
                covered_listener_accounts.add(safe_account)
            if effective_code == "OPEND_NEEDS_PHONE_VERIFY" or (
                raw_failure_code == "OPEND_LOGIN_ACTION_REQUIRED"
                and raw_login_state in {"", "UNKNOWN", "OPEND_NEEDS_PHONE_VERIFY"}
            ):
                if safe_account is None:
                    covered_opend_phone_verify_global = True
                else:
                    covered_opend_phone_verify_accounts.add(safe_account)

        # Anchor occurred_at to reserved_at (never last_attempt_at) to prevent 600s retry spam.
        # When an incident is reopened after a cancelled recovery (state_changed_at set by writer),
        # advance occurred_at to state_changed_at so incremental cursors never miss the reopen.
        reserved_at = normalize_timestamp_to_utc(entry.get("reserved_at"))
        first_error_at = normalize_timestamp_to_utc(entry.get("first_error_at"))
        state_changed_at = normalize_timestamp_to_utc(entry.get("state_changed_at"))
        if incident_state == "resolved":
            resolved_ts = (
                normalize_timestamp_to_utc(entry.get("recovered_at"))
                or normalize_timestamp_to_utc(entry.get("retired_at"))
            )
            occurred_at = resolved_ts or reserved_at or first_error_at or file_anchor
            if unit_category == "tick" and safe_market is not None and not is_delivery_meta:
                for code_key in (effective_code, raw_failure_code):
                    rk = (safe_market, code_key, safe_account, safe_stage)
                    prev_resolved = resolved_tick_times.get(rk)
                    if prev_resolved is None or occurred_at > prev_resolved:
                        resolved_tick_times[rk] = occurred_at
        else:
            base_active_ts = reserved_at or first_error_at or file_anchor
            if state_changed_at is not None and state_changed_at > base_active_ts:
                occurred_at = state_changed_at
            else:
                occurred_at = base_active_ts
        first_seen_at = first_error_at or reserved_at or file_anchor
        if first_seen_at > occurred_at:
            first_seen_at = occurred_at

        rb_market = resolve_readback_market(
            safe_market,
            explicit_config_key=config_key,
            runtime_root=runtime_root,
            profile_markets=profile_markets,
            preferred_market=locator.config_path_market,
        )
        if effective_code in {
            "TRADE_RECEIPT_UNCONFIRMED",
            "NOTIFICATION_DELIVERY_UNCONFIRMED",
            "SYSTEM_RECOVERY_DELIVERY_UNCONFIRMED",
        }:
            readback_cmd = _receipt_readback_cmd(
                error_code=effective_code,
                account=safe_account,
                market=rb_market,
                locator=locator,
                warnings=warnings,
            )
        elif effective_code == "SERVICE_TERMINAL_FAILURE":
            readback_cmd = _status_readback_cmd(
                market=rb_market,
                include_service_status=True,
                locator=locator,
                warnings=warnings,
            )
        elif unit_category == "trade_intake":
            readback_cmd = _quality_readback_cmd(
                account=safe_account,
                market=safe_market,
                locator=locator,
                warnings=warnings,
            )
        else:
            readback_cmd = _status_readback_cmd(
                market=rb_market,
                locator=locator,
                warnings=warnings,
            )

        # Preserve exact v1 scope_key for full backward-compatibility of fingerprints & cursors.
        # Attach a case-sensitive opaque internal sub_key derived from raw_unit for all non-tick
        # unit categories (service, trade_intake, opend) so distinct units under one v1 fingerprint
        # never cancel each other (while tick retains sub_key=None for S1/S2 arbitration).
        scope_key = (
            f"unit:{unit_category}:market:{safe_market or 'all'}:"
            f"account:{safe_account or 'all'}:stage:{safe_stage}"
        )
        sub_key = (
            f"u:{hashlib.sha256(raw_unit.encode('utf-8')).hexdigest()[:16]}"
            if (unit_category != "tick" and raw_unit)
            else None
        )
        error_reason = _system_alert_error_reason(
            entry,
            safe_unit=safe_unit,
            safe_stage=safe_stage,
            effective_code=effective_code,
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
                error_reason=error_reason,
                state=incident_state,
                observed_at_utc=occurred_at,
                sub_key=sub_key,
            )
        )

    return (
        candidates,
        covered_tick_keys,
        resolved_tick_times,
        covered_tick_markets,
        covered_listener_accounts,
        covered_opend_phone_verify_global,
        covered_opend_phone_verify_accounts,
    )


def _collect_tick_cron_incidents(
    *,
    shared_state_dir: Path,
    runtime_root: Path,
    config_key: Optional[str],
    covered_tick_keys: set[tuple[str, str, Optional[str], str]],
    resolved_tick_times: Mapping[tuple[str, str, Optional[str], str], datetime] = {},
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    profile_markets: tuple[str, ...] = (),
    warnings: Optional[list[str]] = None,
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
        event_at = normalize_timestamp_to_utc(payload.get("event_at_utc")) or mtime_utc or _EPOCH_UTC

        raw_accounts = payload.get("accounts")
        sanitized_accounts: list[str] = []
        if isinstance(raw_accounts, list):
            for item in raw_accounts:
                acc = sanitize_account(item)
                if acc is not None and acc not in sanitized_accounts:
                    sanitized_accounts.append(acc)

        stage = sanitize_stage(payload.get("stage"))
        s2_markets.add(market)
        if (market, effective_code, None, stage) in covered_tick_keys:
            continue
        all_resolved_ts = resolved_tick_times.get((market, effective_code, None, stage))
        if all_resolved_ts is not None and all_resolved_ts > event_at:
            continue

        safe_account: Optional[str] = None
        if sanitized_accounts:
            # Exclude accounts covered by active S1 OR superseded by a strictly newer S1 recovery
            # (strict `>` preserves equal-timestamp active-wins fail-safe arbitration).
            uncovered_accounts = [
                acc
                for acc in sanitized_accounts
                if (market, effective_code, acc, stage) not in covered_tick_keys
                and not (
                    (acc_resolved := resolved_tick_times.get((market, effective_code, acc, stage))) is not None
                    and acc_resolved > event_at
                )
            ]
            if not uncovered_accounts:
                continue
            if len(uncovered_accounts) == 1:
                safe_account = uncovered_accounts[0]

        day_anchor = utc_day_start(event_at)
        episode_started_at = normalize_timestamp_to_utc(payload.get("episode_started_at"))
        occurred_anchor = min(episode_started_at, event_at) if episode_started_at is not None else day_anchor
        rb_market = resolve_readback_market(
            market,
            explicit_config_key=config_key,
            runtime_root=runtime_root,
            profile_markets=profile_markets,
            preferred_market=locator.config_path_market,
        )
        scope_key = f"unit:tick:market:{market}:account:{safe_account or 'all'}:stage:{stage}"

        candidates.append(
            IncidentCandidate(
                category="tick",
                error_code=effective_code,
                scope_key=scope_key,
                severity=_severity_for_code(effective_code),
                occurred_at_utc=occurred_anchor,
                first_seen_at_utc=occurred_anchor,
                source="tick_cron",
                account=safe_account,
                summary=_system_alert_summary(
                    unit_category="tick",
                    error_code=effective_code,
                    market=market,
                    account=safe_account,
                ),
                suggested_readback_cmd=_status_readback_cmd(
                    market=rb_market,
                    locator=locator,
                    warnings=warnings,
                ),
                error_reason=_tick_cron_error_reason(payload, safe_stage=stage),
                state="active",
                observed_at_utc=event_at,
            )
        )

    return candidates, s2_markets


def _resolve_market_configured_accounts(
    *,
    config_key: Optional[str],
    locator: _ReadbackLocator,
    runtime_root: Path,
) -> Optional[frozenset[str]]:
    """Best-effort read-only resolution of configured accounts for the queried market."""
    candidate: Optional[Path] = None
    if locator.config_path is not None:
        if config_key is None or locator.config_path_market in (None, config_key):
            candidate = locator.config_path
    if candidate is None and config_key in {"us", "hk"}:
        from_profile = dict(locator.profile_config_paths).get(config_key)
        if from_profile is not None:
            candidate = Path(from_profile)
        else:
            fallback = (runtime_root / f"config.{config_key}.json").resolve()
            if fallback.exists():
                candidate = fallback
    if candidate is None:
        return None
    status, payload, _mtime = _read_json_readonly(candidate, follow_symlinks=False)
    if status != "ok" or not isinstance(payload, Mapping):
        return None
    raw_accounts = payload.get("accounts")
    if isinstance(raw_accounts, str):
        raw_items: list[Any] = [raw_accounts]
    elif isinstance(raw_accounts, list):
        raw_items = raw_accounts
    else:
        return None
    resolved = frozenset(
        acct for item in raw_items if (acct := sanitize_account(item)) is not None
    )
    return resolved or None


def _collect_opend_pending_incidents(
    *,
    shared_state_dir: Path,
    runtime_root: Path,
    config_key: Optional[str],
    covered_opend_phone_verify: bool,
    covered_opend_phone_verify_accounts: set[str] | frozenset[str] = frozenset(),
    market_accounts: Optional[frozenset[str]] = None,
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    profile_markets: tuple[str, ...] = (),
    warnings: Optional[list[str]] = None,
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
    rb_market = resolve_readback_market(
        None,
        explicit_config_key=config_key,
        runtime_root=runtime_root,
        profile_markets=profile_markets,
        preferred_market=locator.config_path_market,
    )
    readback_cmd = _status_readback_cmd(
        market=rb_market,
        locator=locator,
        warnings=warnings,
    )

    raw_entries = payload.get("entries")
    valid_entries = (
        [value for value in raw_entries.values() if isinstance(value, Mapping)]
        if isinstance(raw_entries, Mapping)
        else []
    )
    is_global_marker = bool(payload.get("global_pending")) or not valid_entries
    has_shared_entry = any(
        str(entry.get("capability") or "").strip().lower() != "broker"
        for entry in valid_entries
    )

    candidates: list[IncidentCandidate] = []
    needs_global = is_global_marker or has_shared_entry
    broker_account_times: dict[str, datetime] = {}

    if not needs_global:
        for entry in valid_entries:
            raw_accounts = entry.get("accounts")
            sanitized_entry_accounts = (
                [
                    acct
                    for item in raw_accounts
                    if (acct := sanitize_account(item)) is not None
                ]
                if isinstance(raw_accounts, list)
                else []
            )
            if not sanitized_entry_accounts:
                needs_global = True
                continue
            entry_detected_at = normalize_timestamp_to_utc(entry.get("detected_at_utc")) or detected_at
            for acct in sanitized_entry_accounts:
                prev = broker_account_times.get(acct)
                if prev is None or entry_detected_at < prev:
                    broker_account_times[acct] = entry_detected_at

    if needs_global:
        candidates.append(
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
                suggested_readback_cmd=readback_cmd,
                error_reason="opend_phone_verify_pending",
                state="active",
                observed_at_utc=detected_at,
            )
        )
        return candidates

    for acct in sorted(broker_account_times):
        if market_accounts is not None and acct not in market_accounts:
            continue
        if acct in covered_opend_phone_verify_accounts:
            continue
        acct_detected_at = broker_account_times[acct]
        candidates.append(
            IncidentCandidate(
                category="opend",
                error_code="OPEND_NEEDS_PHONE_VERIFY",
                scope_key=f"unit:opend:market:all:account:{acct}:stage:phone_verify",
                severity="critical",
                occurred_at_utc=acct_detected_at,
                first_seen_at_utc=acct_detected_at,
                source="opend_guard",
                account=acct,
                summary=_system_alert_summary(
                    unit_category="opend",
                    error_code="OPEND_NEEDS_PHONE_VERIFY",
                    market=None,
                    account=acct,
                ),
                suggested_readback_cmd=readback_cmd,
                error_reason="opend_phone_verify_pending",
                state="active",
                observed_at_utc=acct_detected_at,
            )
        )
    return candidates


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
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    profile_markets: tuple[str, ...] = (),
    artifact_app_version: Optional[str] = None,
    warnings: Optional[list[str]] = None,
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
        rb_market = resolve_readback_market(
            safe_market,
            explicit_config_key=config_key,
            runtime_root=runtime_root,
            profile_markets=profile_markets,
            preferred_market=locator.config_path_market,
        )
        if check_id in {"RT-OM-001", "RT-OM-003"}:
            readback_cmd = _status_readback_cmd(
                market=rb_market,
                include_service_status=True,
                locator=locator,
                warnings=warnings,
            )
        elif check_id == "RT-OM-002":
            readback_cmd = _quality_readback_cmd(
                account=safe_account,
                market=safe_market,
                locator=locator,
                warnings=warnings,
            )
        else:
            readback_cmd = _status_readback_cmd(
                market=rb_market,
                locator=locator,
                warnings=warnings,
            )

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
                app_version=artifact_app_version,
                error_reason=_quality_check_error_reason(check_id, chk),
                state="active",
                observed_at_utc=check_observed,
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
                        locator=locator,
                        warnings=warnings,
                    ),
                    app_version=artifact_app_version,
                    error_reason=_quality_check_error_reason(check_id, chk, convergence=convergence),
                    state="active",
                    observed_at_utc=check_observed,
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
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    profile_markets: tuple[str, ...] = (),
    repo_app_version: Optional[str] = None,
    warnings: Optional[list[str]] = None,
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
                suggested_readback_cmd=_quality_readback_cmd(
                    account=None, market=None, locator=locator, warnings=warnings
                ),
                error_reason="status_artifact_unreadable",
                state="active",
                observed_at_utc=anchor,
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
                    suggested_readback_cmd=_quality_readback_cmd(
                        account=None, market=None, locator=locator, warnings=warnings
                    ),
                    error_reason="status_artifact_schema_invalid",
                    state="active",
                    observed_at_utc=anchor,
                )
            )
        else:
            producer = validated.get("producer")
            status_artifact_version: Optional[str] = None
            if isinstance(producer, Mapping):
                producer_instance_id = sanitize_instance_id(producer.get("instance_id"))
                if repo_app_version is None:
                    status_artifact_version = sanitize_app_version(producer.get("producer_version"))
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
                locator=locator,
                profile_markets=profile_markets,
                artifact_app_version=status_artifact_version,
                warnings=warnings,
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
                suggested_readback_cmd=_quality_readback_cmd(
                    account=None, market=None, locator=locator, warnings=warnings
                ),
                error_reason="integrity_artifact_unreadable",
                state="active",
                observed_at_utc=anchor,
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
                    suggested_readback_cmd=_quality_readback_cmd(
                        account=None, market=None, locator=locator, warnings=warnings
                    ),
                    error_reason="integrity_artifact_schema_invalid",
                    state="active",
                    observed_at_utc=anchor,
                )
            )
        else:
            integrity_exists = True
            integrity_artifact_version: Optional[str] = None
            if repo_app_version is None:
                i_producer = validated_integrity.get("producer")
                if isinstance(i_producer, Mapping):
                    integrity_artifact_version = sanitize_app_version(i_producer.get("producer_version"))
            integrity_extracted, i_ledger_ts = _extract_quality_candidates_from_payload(
                payload=validated_integrity,
                file_mtime=i_mtime or _EPOCH_UTC,
                runtime_root=runtime_root,
                config_key=config_key,
                control_mismatches=control_mismatches,
                covered_tick_markets=covered_tick_markets,
                covered_listener_accounts=covered_listener_accounts,
                suppress_passes=status_passes,
                locator=locator,
                profile_markets=profile_markets,
                artifact_app_version=integrity_artifact_version,
                warnings=warnings,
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
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    profile_markets: tuple[str, ...] = (),
    warnings: Optional[list[str]] = None,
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
    rb_market = resolve_readback_market(
        None,
        explicit_config_key=config_key,
        runtime_root=runtime_root,
        profile_markets=profile_markets,
        preferred_market=locator.config_path_market,
    )
    if rb_market in {"us", "hk"}:
        readback_cmd = _status_readback_cmd(market=rb_market, locator=locator, warnings=warnings)
    elif integrity_artifact_exists:
        readback_cmd = _quality_integrity_readback_cmd(locator=locator, warnings=warnings)
    else:
        readback_cmd = _quality_readback_cmd(account=None, market=None, locator=locator, warnings=warnings)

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
            error_reason=_projection_verify_error_reason(payload),
            state="active",
            observed_at_utc=generated_at,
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
    locator: _ReadbackLocator = _EMPTY_LOCATOR,
    profile_markets: tuple[str, ...] = (),
) -> list[IncidentCandidate]:
    """Probe ledger SQLite readability and collect aggregated trade_inbox faults (S6)."""
    candidates: list[IncidentCandidate] = []
    rb_market = resolve_readback_market(
        None,
        explicit_config_key=config_key,
        runtime_root=runtime_root,
        profile_markets=profile_markets,
        preferred_market=locator.config_path_market,
    )

    ledger_status, _ledger_ok, ledger_mtime = _run_sqlite_readonly_query(
        ledger_db_path,
        _probe_ledger_sqlite,
        follow_symlinks=follow_symlinks,
    )
    if ledger_status == "busy":
        _append_unique_warning(warnings, "sqlite_read_busy:ledger")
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
                suggested_readback_cmd=_status_readback_cmd(
                    market=rb_market, locator=locator, warnings=warnings
                ),
                error_reason="sqlite_unreadable_or_corrupt",
                state="active",
                observed_at_utc=anchor,
            )
        )

    inbox_status, inbox_rows, inbox_mtime = _run_sqlite_readonly_query(
        inbox_db_path,
        _query_trade_inbox_faults,
        follow_symlinks=follow_symlinks,
    )
    if inbox_status == "busy":
        _append_unique_warning(warnings, "sqlite_read_busy:trade_inbox")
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
                suggested_readback_cmd=_status_readback_cmd(
                    market=rb_market, locator=locator, warnings=warnings
                ),
                error_reason="sqlite_unreadable_or_corrupt",
                state="active",
                observed_at_utc=anchor,
            )
        )
    elif inbox_status == "ok" and inbox_rows:
        file_anchor = inbox_mtime or _EPOCH_UTC
        readback_cmd = _status_readback_cmd(
            market=rb_market, locator=locator, warnings=warnings
        )
        summary_label = {
            "TRADE_INBOX_IDENTITY_NEEDS_REVIEW": "Trade inbox rows quarantined pending identity review",
            "TRADE_INBOX_CONFLICT": "Trade inbox rows marked with broker conflict",
            "TRADE_INBOX_RETRY_EXHAUSTED": "Trade inbox rows exhausted retry budget",
        }
        reason_label = {
            "TRADE_INBOX_IDENTITY_NEEDS_REVIEW": "status=identity_needs_review",
            "TRADE_INBOX_CONFLICT": "status=conflict",
            "TRADE_INBOX_RETRY_EXHAUSTED": "retry_budget_exhausted",
        }
        for error_code, raw_source, count, first_ms, last_ms in inbox_rows:
            safe_source = sanitize_trade_inbox_source(raw_source)
            first_seen = timestamp_ms_to_utc(first_ms) or file_anchor
            occurred_at = timestamp_ms_to_utc(last_ms) or first_seen
            if first_seen > occurred_at:
                first_seen = occurred_at
            label = summary_label.get(error_code, "Trade inbox fault detected")
            detail = reason_label.get(error_code, "trade_inbox_fault")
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
                    error_reason=f"source={safe_source}; {detail}",
                    state="active",
                    observed_at_utc=occurred_at,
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
    include_resolved: bool = False,
    allow_default_profile_probe: bool = True,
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
    warnings: list[str] = []
    paths = _resolve_incident_paths(
        repo_root=repo_root,
        runtime_root=runtime_root,
        config_path=config_path,
        db_path=db_path,
        profile_path=profile_path,
        allow_default_profile_probe=allow_default_profile_probe,
        warnings=warnings,
    )
    repo_app_version = _read_app_version(repo_root=repo_root)

    market_configured_accounts = _resolve_market_configured_accounts(
        config_key=safe_config_key,
        locator=paths.locator,
        runtime_root=paths.runtime_root,
    )
    (
        s1_candidates,
        covered_tick_keys,
        resolved_tick_times,
        s1_tick_markets,
        covered_listener_accounts,
        covered_opend_phone_verify,
        covered_opend_phone_verify_accounts,
    ) = _collect_system_alert_incidents(
        shared_state_dir=paths.shared_state_dir,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        market_accounts=market_configured_accounts,
        locator=paths.locator,
        profile_markets=paths.profile_markets,
        warnings=warnings,
    )
    s2_candidates, s2_tick_markets = _collect_tick_cron_incidents(
        shared_state_dir=paths.shared_state_dir,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        covered_tick_keys=covered_tick_keys,
        resolved_tick_times=resolved_tick_times,
        locator=paths.locator,
        profile_markets=paths.profile_markets,
        warnings=warnings,
    )
    s3_candidates = _collect_opend_pending_incidents(
        shared_state_dir=paths.shared_state_dir,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        covered_opend_phone_verify=covered_opend_phone_verify,
        covered_opend_phone_verify_accounts=covered_opend_phone_verify_accounts,
        market_accounts=market_configured_accounts,
        locator=paths.locator,
        profile_markets=paths.profile_markets,
        warnings=warnings,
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
        locator=paths.locator,
        profile_markets=paths.profile_markets,
        repo_app_version=repo_app_version,
        warnings=warnings,
    )
    s5_candidates = _collect_projection_verify_incidents(
        shared_state_dir=paths.shared_state_dir,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        latest_ledger_quality_fail_ts=latest_ledger_quality_fail_ts,
        integrity_artifact_exists=integrity_artifact_exists,
        locator=paths.locator,
        profile_markets=paths.profile_markets,
        warnings=warnings,
    )
    s6_candidates = _collect_sqlite_incidents(
        ledger_db_path=paths.ledger_db_path,
        inbox_db_path=paths.inbox_db_path,
        runtime_root=paths.runtime_root,
        config_key=safe_config_key,
        warnings=warnings,
        follow_symlinks=explicit_db,
        locator=paths.locator,
        profile_markets=paths.profile_markets,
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
        app_version=repo_app_version,
        include_resolved=include_resolved,
    )
    meta: dict[str, Any] = {
        "read_only": True,
        "runtime_root_source": paths.runtime_root_source,
    }
    if paths.profile_source is not None:
        meta["profile_source"] = paths.profile_source
    return data, warnings, meta


def format_incidents_text(
    data: Mapping[str, Any],
    *,
    warnings: Optional[Sequence[str]] = None,
) -> str:
    """Format an om.incidents.v1 payload as concise human-readable text."""
    lines = [
        f"options-monitor incidents ({data.get('instance') or DEFAULT_INSTANCE_ID})",
        f"count={int(data.get('count') or 0)} has_more={bool(data.get('has_more'))}",
        f"next_cursor={data.get('next_cursor') or ''}",
    ]
    incidents = data.get("incidents") if isinstance(data.get("incidents"), list) else []
    if not incidents:
        lines.append("no active incidents")
    else:
        for item in incidents:
            if not isinstance(item, Mapping):
                continue
            acct = item.get("account") or "-"
            state = item.get("state") or "active"
            ver = item.get("app_version") or "-"
            lines.append(
                f"- [{item.get('severity')}] {item.get('error_code')} "
                f"state={state} version={ver} "
                f"source={item.get('source')} account={acct} "
                f"count={item.get('occurrence_count')} occurred_at={item.get('occurred_at')}"
            )
            lines.append(f"  summary: {item.get('summary')}")
            if item.get("error_reason"):
                lines.append(f"  reason: {item.get('error_reason')}")
            lines.append(f"  readback: {item.get('suggested_readback_cmd')}")
    safe_warnings = [
        safe
        for raw in (warnings or ())
        if (safe := sanitize_error_reason(raw)) is not None
    ]
    if safe_warnings:
        lines.append("warnings:")
        for w in safe_warnings:
            lines.append(f"- {w}")
    return "\n".join(lines) + "\n"


__all__ = [
    "MAX_STATE_FILE_BYTES",
    "format_incidents_text",
    "list_incidents",
    "resolve_readback_market",
]
