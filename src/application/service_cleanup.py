from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from functools import cmp_to_key
import shutil
import stat
import time
import subprocess
from pathlib import Path
from typing import Any, Callable

from src.application.agent_tool_contracts import AgentToolError
from src.application.file_locks import register_held_transition_guard, single_instance_lock
from src.application.service_deploy import GROUP_QUERY_REVIEW, has_group_query_deployment
from src.application.version_check import VERSION_RE, compare_versions

_RESOLVED_MANIFEST_STATES = frozenset({"prepared", "completed", "restored"})


def _normalize_legacy_manifest_version(raw: str, *, allow_strip: bool = False) -> str | None:
    text = raw.strip() if allow_strip else raw
    if not text or text != text.strip():
        return None
    normalized = text[1:] if text.startswith("v") else text
    if not VERSION_RE.fullmatch(normalized):
        return None
    return normalized


def _is_settled_legacy_v46127_committed_manifest(
    *,
    manifest_path: Path,
    raw: dict[str, Any],
    active_release_dir: Path | None,
    upgrade_status: dict[str, Any] | None,
) -> bool:
    """Distinguish authentic pre-Plan-B settled 'committed' manifests from interrupted transitions.

    Pre-Plan-B releases (including v4.6.127 and earlier) wrote:
      {"schema_version": 1, "state": "committed", "artifacts": [...], "committed": [...]}
    without 'operation', 'previous_version', or 'target_version'.
    Only treat such a manifest as settled when:
      1. committed has no duplicate live_paths and covers artifacts 1:1 (artifacts must be present),
      2. every committed live_path exists on disk as a regular non-symlink file, and
      3. staging dir "<from>-to-<to>" has distinct valid versions corroborated against the active
         reference version: either <to> == reference_ver (current active release) or both
         <from> < reference_ver and <to> < reference_ver (strictly superseded legacy transition).
         Never accept A->A already_current, interrupted forward (<to> > ref), or interrupted
         rollback (<from> >= ref with <to> != ref).
    """
    if str(raw.get("state") or "").strip().lower() != "committed":
        return False
    if any(key in raw for key in ("operation", "previous_version", "target_version")):
        return False
    committed = raw.get("committed")
    if not isinstance(committed, list) or not committed:
        return False
    committed_paths: list[Path] = []
    for item in committed:
        if not isinstance(item, dict):
            return False
        live_raw = str(item.get("live_path") or "").strip()
        if not live_raw:
            return False
        live_path = Path(live_raw).expanduser()
        if live_path.is_symlink() or not live_path.is_file():
            return False
        try:
            committed_paths.append(live_path.resolve())
        except OSError:
            return False
    # Reject duplicate entries (e.g. [us, us] masking missing hk).
    if len(committed_paths) != len(set(committed_paths)):
        return False
    # R1-02: Real v4.6.127 manifests always write "artifacts"; missing/empty/non-list MUST fail closed.
    artifacts = raw.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        return False
    artifact_paths: list[Path] = []
    for item in artifacts:
        if not isinstance(item, dict):
            return False
        art_raw = str(item.get("live_path") or "").strip()
        if not art_raw:
            return False
        art_path = Path(art_raw).expanduser()
        if art_path.is_symlink() or not art_path.is_file():
            return False
        try:
            artifact_paths.append(art_path.resolve())
        except OSError:
            return False
    if len(artifact_paths) != len(set(artifact_paths)):
        return False
    if set(committed_paths) != set(artifact_paths):
        return False
    # Corroborate strictly against valid "<from>-to-<to>" versions (never A->A or malformed names).
    stage_name = manifest_path.parent.name
    stage_parts = stage_name.split("-to-")
    if len(stage_parts) != 2:
        return False
    from_ver = _normalize_legacy_manifest_version(stage_parts[0], allow_strip=False)
    to_ver = _normalize_legacy_manifest_version(stage_parts[1], allow_strip=False)
    if from_ver is None or to_ver is None or from_ver == to_ver:
        return False
    if isinstance(upgrade_status, dict):
        st = str(upgrade_status.get("status") or "").strip()
        if st in {"runtime_preparing", "runtime_prepared", "switching", "committing", "committed_pending_verify"}:
            return False
    reference_ver: str | None = None
    if active_release_dir is not None:
        try:
            resolved_active = active_release_dir.resolve()
            active_name_raw = resolved_active.name
        except OSError:
            resolved_active = active_release_dir
            active_name_raw = active_release_dir.name
        active_name = _normalize_legacy_manifest_version(active_name_raw, allow_strip=False)
        if active_name is None:
            return False
        version_file = resolved_active / "VERSION"
        if version_file.is_file():
            try:
                version_raw = version_file.read_text(encoding="utf-8")
            except OSError:
                return False
            version_text = _normalize_legacy_manifest_version(version_raw, allow_strip=True)
            if version_text is None or active_name != version_text:
                return False
            reference_ver = version_text
        else:
            reference_ver = active_name
    elif isinstance(upgrade_status, dict):
        st = str(upgrade_status.get("status") or "").strip()
        if (
            st == "upgraded"
            and upgrade_status.get("ok") is True
            and upgrade_status.get("confirmed") is not False
            and upgrade_status.get("changed") is not False
            and upgrade_status.get("symlink_switched") is not False
        ):
            rec_target = _normalize_legacy_manifest_version(
                str(upgrade_status.get("target_version") or ""),
                allow_strip=True,
            )
            rec_prev_raw = str(upgrade_status.get("current_version") or "").strip()
            rec_prev = rec_prev_raw[1:] if rec_prev_raw.startswith("v") else rec_prev_raw
            if rec_target is not None and rec_prev != rec_target:
                rec_prev_norm = _normalize_legacy_manifest_version(rec_prev_raw, allow_strip=True)
                if rec_prev_norm is not None:
                    try:
                        if compare_versions(rec_prev_norm, rec_target) == 0:
                            return False
                    except ValueError:
                        return False
                reference_ver = rec_target
    if reference_ver is None:
        return False
    try:
        if compare_versions(from_ver, to_ver) == 0:
            return False
        to_cmp = compare_versions(to_ver, reference_ver)
        if to_cmp == 0:
            return True
        from_cmp = compare_versions(from_ver, reference_ver)
        return from_cmp < 0 and to_cmp < 0
    except ValueError:
        return False


def find_pending_upgrade_manifests(
    runtime_root: Path,
    *,
    active_release_dir: Path | None = None,
    upgrade_status: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return any unresolved or unreadable upgrade transition manifests under runtime_root/upgrade_staging."""
    staging_parent = runtime_root / "upgrade_staging"
    if not staging_parent.is_dir():
        return []
    pending: list[dict[str, Any]] = []
    for manifest_path in sorted(staging_parent.glob("*/manifest.json")):
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            pending.append(
                {
                    "manifest_path": str(manifest_path),
                    "staging_root": str(manifest_path.parent),
                    "state": "corrupt",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        if not isinstance(raw, dict):
            pending.append(
                {
                    "manifest_path": str(manifest_path),
                    "staging_root": str(manifest_path.parent),
                    "state": "corrupt",
                    "error": "manifest payload must be a JSON object",
                }
            )
            continue
        state = str(raw.get("state") or "").strip().lower()
        if state in _RESOLVED_MANIFEST_STATES:
            continue
        if _is_settled_legacy_v46127_committed_manifest(
            manifest_path=manifest_path,
            raw=raw,
            active_release_dir=active_release_dir,
            upgrade_status=upgrade_status,
        ):
            continue
        pending.append(
            {
                "manifest_path": str(manifest_path),
                "staging_root": str(manifest_path.parent),
                "state": state or "unknown",
                "operation": raw.get("operation"),
                "previous_version": raw.get("previous_version"),
                "target_version": raw.get("target_version"),
                "previous_dir": raw.get("previous_dir"),
                "target_dir": raw.get("target_dir"),
                "committed_count": len(raw.get("committed") or []) if isinstance(raw.get("committed"), list) else 0,
                "restore_errors": list(raw.get("restore_errors") or []) if isinstance(raw.get("restore_errors"), list) else [],
                "payload": raw,
            }
        )
    return pending

_KNOWN_LEGACY_PLUGIN_IDS = frozenset(
    {
        "pm",
        "position-advice",
        "feishu",
        "wechat",
        "market-opend",
        "broker-futu",
        "broker-longbridge",
    }
)
_LEGACY_HASH_DIR_RE = re.compile(r"^[0-9a-f]{24}$")


def _legacy_plugin_store_identity(release_path: Path) -> str:
    return hashlib.sha256(str(release_path.resolve()).encode("utf-8")).hexdigest()[:24]


def _legacy_store_contains_group_query_bot(store_dir: Path) -> bool:
    candidate = store_dir / "group-query-bot"
    if candidate.exists() or candidate.is_symlink():
        return True
    try:
        children = list(store_dir.iterdir())
    except OSError:
        return False
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        receipt_path = child / "receipt.json"
        if receipt_path.is_symlink() or not receipt_path.is_file():
            continue
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if isinstance(receipt, dict) and receipt.get("plugin_id") == "group-query-bot":
            return True
    return False


def _classify_orphan_legacy_store(
    entry: Path,
    *,
    legacy_root: Path,
    releases_root: Path,
    existing_or_retained_identities: set[str],
) -> tuple[bool, str]:
    if legacy_root.is_symlink() or not legacy_root.is_dir():
        return False, "legacy_root_invalid_or_symlink"
    try:
        entry_info = entry.lstat()
    except OSError:
        return False, "unreadable_entry"
    if stat.S_ISLNK(entry_info.st_mode) or not stat.S_ISDIR(entry_info.st_mode):
        return False, "symlink_or_non_dir_entry"
    if entry.parent != legacy_root or not _LEGACY_HASH_DIR_RE.fullmatch(entry.name):
        return False, "unknown_parent_entry"
    if entry.name in existing_or_retained_identities:
        return False, "owned_by_existing_or_retained_release"
    if _legacy_store_contains_group_query_bot(entry):
        return False, "group_query_manual_review_required"

    try:
        children = sorted(entry.iterdir(), key=lambda p: p.name)
    except OSError:
        return False, "unreadable_directory"

    plugin_dirs: list[Path] = []
    for child in children:
        try:
            child_info = child.lstat()
        except OSError:
            return False, f"unreadable_child:{child.name}"
        if stat.S_ISLNK(child_info.st_mode):
            return False, f"symlink_child:{child.name}"
        if child.name == ".lock":
            if not stat.S_ISREG(child_info.st_mode):
                return False, "invalid_lock_entry"
            continue
        if child.name in _KNOWN_LEGACY_PLUGIN_IDS and stat.S_ISDIR(child_info.st_mode):
            plugin_dirs.append(child)
            continue
        return False, f"unknown_child:{child.name}"

    if not plugin_dirs:
        return False, "no_known_plugin_directories"

    resolved_releases = releases_root.resolve()
    for pdir in plugin_dirs:
        receipt_path = pdir / "receipt.json"
        try:
            receipt_info = receipt_path.lstat()
        except OSError:
            return False, f"missing_receipt:{pdir.name}"
        if stat.S_ISLNK(receipt_info.st_mode) or not stat.S_ISREG(receipt_info.st_mode):
            return False, f"invalid_receipt_file:{pdir.name}"
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False, f"unreadable_receipt:{pdir.name}"
        if not isinstance(receipt, dict):
            return False, f"invalid_receipt_schema:{pdir.name}"
        if receipt.get("schema_version") != 1 or receipt.get("plugin_id") != pdir.name:
            return False, f"receipt_metadata_mismatch:{pdir.name}"
        raw_repo = receipt.get("repo_root")
        if not isinstance(raw_repo, str) or not raw_repo.strip() or raw_repo != raw_repo.strip():
            return False, f"receipt_repo_root_invalid:{pdir.name}"
        repo_path = Path(raw_repo)
        if not repo_path.is_absolute() or any(part in {"..", "."} for part in repo_path.parts):
            return False, f"receipt_repo_root_outside_releases:{pdir.name}"
        try:
            repo_parent = repo_path.parent.resolve()
        except OSError:
            return False, f"receipt_repo_root_outside_releases:{pdir.name}"
        if repo_parent != resolved_releases or repo_path == resolved_releases:
            return False, f"receipt_repo_root_outside_releases:{pdir.name}"
        if repo_path.exists() or repo_path.is_symlink():
            return False, f"owner_release_still_exists:{pdir.name}"
        if hashlib.sha256(raw_repo.encode("utf-8")).hexdigest()[:24] != entry.name:
            return False, f"receipt_identity_mismatch:{pdir.name}"

    return True, "verified_orphan"


def _plan_legacy_plugin_store_cleanup(
    *,
    releases: Path,
    all_releases: list[Path],
    kept_set: set[Path],
    delete_releases: list[Path],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    legacy_root = releases / ".om-plugins"
    if not legacy_root.exists() and not legacy_root.is_symlink():
        return [], []
    if legacy_root.is_symlink() or not legacy_root.is_dir():
        return [], [{"path": str(legacy_root), "reason": "legacy_root_invalid_or_symlink"}]

    delete_by_identity = {
        _legacy_plugin_store_identity(path): path for path in delete_releases
    }
    existing_or_retained_identities: set[str] = {
        _legacy_plugin_store_identity(path) for path in kept_set
    }
    for path in all_releases:
        existing_or_retained_identities.add(_legacy_plugin_store_identity(path))
    # Also protect any other direct non-symlink directory under releases/ (e.g. non-release dirs).
    try:
        for sibling in releases.iterdir():
            if sibling.name == ".om-plugins" or sibling.is_symlink() or not sibling.is_dir():
                continue
            existing_or_retained_identities.add(_legacy_plugin_store_identity(sibling))
    except OSError:
        pass

    delete_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []
    try:
        entries = sorted(legacy_root.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        return [], [{"path": str(legacy_root), "reason": f"unreadable_legacy_root:{exc}"}]

    for entry in entries:
        if entry.name in delete_by_identity:
            paired_release = delete_by_identity[entry.name]
            try:
                entry_info = entry.lstat()
            except OSError:
                skipped_items.append({"path": str(entry), "reason": "unreadable_entry"})
                continue
            if stat.S_ISLNK(entry_info.st_mode) or not stat.S_ISDIR(entry_info.st_mode):
                skipped_items.append({"path": str(entry), "reason": "symlink_or_non_dir_entry"})
                continue
            if _legacy_store_contains_group_query_bot(entry):
                skipped_items.append(
                    {
                        "path": str(entry),
                        "paired_release": str(paired_release),
                        "reason": "group_query_manual_review_required",
                    }
                )
                continue
            delete_items.append(
                {
                    "path": str(entry),
                    "identity": entry.name,
                    "kind": "paired_release_plugin_store",
                    "paired_release": str(paired_release),
                    "estimated_bytes": _path_size(entry),
                }
            )
            continue

        eligible, reason = _classify_orphan_legacy_store(
            entry,
            legacy_root=legacy_root,
            releases_root=releases,
            existing_or_retained_identities=existing_or_retained_identities,
        )
        if eligible:
            delete_items.append(
                {
                    "path": str(entry),
                    "identity": entry.name,
                    "kind": "orphan_legacy_plugin_store",
                    "estimated_bytes": _path_size(entry),
                }
            )
        elif reason != "owned_by_existing_or_retained_release":
            skipped_items.append({"path": str(entry), "reason": reason})

    return delete_items, skipped_items


def _default_releases_root(repo_root: Path) -> Path:
    repo = Path(repo_root).expanduser()
    return (repo.parent / "releases").resolve()


def _path_size(path: Path) -> int:
    try:
        info = path.lstat()
    except OSError:
        return 0
    if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        return int(info.st_size)
    if not stat.S_ISDIR(info.st_mode):
        return 0
    total = 0
    pending = [str(path)]
    while pending:
        directory = pending.pop()
        try:
            # A queued directory may have become a symlink since enumeration.
            if os.path.islink(directory):
                total += os.lstat(directory).st_size
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def _release_version(path: Path) -> str:
    version = path.name
    version_path = path / "VERSION"
    if version_path.exists():
        try:
            version = version_path.read_text(encoding="utf-8").strip() or path.name
        except OSError:
            version = path.name
    return version


def _compare_release_dirs_desc(left: tuple[Path, str], right: tuple[Path, str]) -> int:
    left_path, left_version = left
    right_path, right_version = right
    try:
        return -compare_versions(left_version, right_version)
    except Exception:
        if left_path.name == right_path.name:
            return 0
        return -1 if left_path.name > right_path.name else 1


def _release_dirs(releases_root: Path) -> list[Path]:
    if not releases_root.exists():
        return []
    dirs = [
        path
        for path in releases_root.iterdir()
        if path.is_dir() and not path.is_symlink() and (path / "VERSION").is_file()
    ]
    if len(dirs) < 2:
        return dirs
    versioned = [(path, _release_version(path)) for path in dirs]
    return [path for path, _version in sorted(versioned, key=cmp_to_key(_compare_release_dirs_desc))]


def _safe_child(path: Path, *, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _delete_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    shutil.rmtree(path)


def _delete_path_result(path: Path, *, kind: str) -> dict[str, Any]:
    before_bytes = _path_size(path)
    try:
        _delete_path(path)
    except Exception as exc:
        return {
            "path": str(path),
            "kind": kind,
            "ok": False,
            "reason": "delete_failed",
            "error": f"{type(exc).__name__}: {exc}",
            "before_bytes": before_bytes,
            "after_bytes": _path_size(path),
            "freed_bytes": 0,
        }
    after_bytes = _path_size(path)
    return {
        "path": str(path),
        "kind": kind,
        "ok": True,
        "before_bytes": before_bytes,
        "after_bytes": after_bytes,
        "freed_bytes": max(0, before_bytes - after_bytes),
    }


def _mtime_utc(path: Path) -> datetime:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)


def _set_result_item(
    *,
    kind: str,
    path: Path,
    root: Path,
    estimated_bytes: int | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "kind": kind,
        "path": str(path),
        "exists": path.exists(),
        "estimated_bytes": _path_size(path) if estimated_bytes is None else int(estimated_bytes),
    }
    try:
        out["mtime_utc"] = _mtime_utc(path).isoformat()
    except OSError:
        out["mtime_utc"] = None
    try:
        out["relative_path"] = str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        out["relative_path"] = None
    if reason:
        out["reason"] = reason
    return out


def _latest_run_pointer(runtime: Path, runs_root: Path) -> Path | None:
    pointer = runtime / "output_shared" / "state" / "last_run_dir.txt"
    if not pointer.exists() or not pointer.is_file():
        return None
    try:
        target = Path(pointer.read_text(encoding="utf-8").strip()).expanduser().resolve()
    except OSError:
        return None
    if target.exists() and target.is_dir() and _safe_child(target, parent=runs_root):
        return target
    return None


def cleanup_shared_venvs(
    *, cache_root: Path, current_venv: Path, keep_other_venvs: int = 2,
    protected_venvs: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Upgrade-finish retention, confined to direct hash directories in cache/venvs."""
    result: dict[str, Any] = {"ok": True, "status": "cleaned", "deleted_paths": [],
                              "freed_bytes": 0, "operations": [], "keep_other_venvs": keep_other_venvs}
    root = Path(cache_root) / "venvs"
    result["root"] = str(root)
    try:
        if type(keep_other_venvs) is not int or keep_other_venvs < 0:
            raise ValueError("keep_other_venvs must be a non-negative integer")
        if root.is_symlink():
            raise ValueError("venv cache root must not be a symlink")
        root = root.resolve()
        current = Path(current_venv)
        if (not re.fullmatch(r"[0-9a-f]{16}", current.name) or current.is_symlink()
                or not current.is_dir() or current.resolve().parent != root):
            raise ValueError("current venv must be an existing direct hash directory in cache/venvs")
        current = current.resolve()
        candidates = [p for p in root.iterdir() if re.fullmatch(r"[0-9a-f]{16}", p.name)
                      and not p.is_symlink() and p.is_dir() and p.resolve().parent == root]
        others = sorted((p for p in candidates if p != current),
                        key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        protected = {p.resolve() for p in protected_venvs}
        kept = {current, *others[:keep_other_venvs], *protected}
        result["kept_paths"] = sorted(str(p) for p in candidates if p in kept)
        result["protected_paths"] = sorted(str(p) for p in candidates if p in protected)
        for path in others:
            if path in kept:
                continue
            if root.is_symlink() or path.is_symlink() or path.resolve().parent != root:
                raise ValueError("venv cache directory changed during cleanup")
            operation = _delete_path_result(path, kind="shared_venv")
            result["operations"].append(operation)
            result["freed_bytes"] += operation["freed_bytes"]
            if operation["ok"]:
                result["deleted_paths"].append(str(path))
            else:
                result["ok"] = False
        if not result["ok"]:
            result["status"] = "partial_failure"
    except Exception as exc:
        result.update(ok=False, status="cleanup_failed", error=f"{type(exc).__name__}: {exc}")
    return result


def retained_output_runs(
    rows: list[tuple[str, datetime]], *, keep_days: int, keep_count: int, now: datetime, pointer: str | None = None
) -> dict[str, str]:
    """Pure retention owner shared by cleanup and non-applicable archive review."""
    ordered = sorted(rows, key=lambda item: (item[1], item[0]), reverse=True)
    protected = {name: "latest_keep_count" for name, _ in ordered[: max(1, int(keep_count))]}
    if pointer is not None:
        protected[pointer] = "last_run_dir_pointer"
    cutoff = now - timedelta(days=max(0, int(keep_days)))
    for name, mtime in ordered:
        if name not in protected and mtime >= cutoff:
            protected[name] = "within_keep_days"
    return protected


def _output_run_cleanup_plan(
    *,
    runtime_root: Path,
    keep_days: int,
    keep_count: int,
    now: datetime,
) -> dict[str, Any]:
    runs_root = runtime_root / "output_runs"
    keep_days_int = max(0, int(keep_days))
    keep_count_int = max(1, int(keep_count))
    cutoff = now - timedelta(days=keep_days_int)
    base = {
        "enabled": True,
        "root": str(runs_root),
        "root_exists": runs_root.exists() and runs_root.is_dir(),
        "keep_days": keep_days_int,
        "keep_count": keep_count_int,
        "cutoff_utc": cutoff.isoformat(),
        "scanned_count": 0,
        "protected_runs": [],
        "delete_runs": [],
        "estimated_bytes": 0,
    }
    if not runs_root.exists() or not runs_root.is_dir():
        return base

    run_dirs = sorted(
        [item.resolve() for item in runs_root.iterdir() if item.is_dir() and not item.is_symlink()],
        key=lambda item: (_mtime_utc(item), item.name),
        reverse=True,
    )
    pointer = _latest_run_pointer(runtime_root, runs_root)
    protected_names = retained_output_runs(
        [(item.name, _mtime_utc(item)) for item in run_dirs],
        keep_days=keep_days_int,
        keep_count=keep_count_int,
        now=now,
        pointer=pointer.name if pointer is not None else None,
    )
    protected = {item: protected_names[item.name] for item in run_dirs if item.name in protected_names}
    delete_runs: list[dict[str, Any]] = []
    protected_runs: list[dict[str, Any]] = []
    for run_dir in run_dirs:
        if run_dir in protected:
            protected_runs.append(
                _set_result_item(kind="output_run", path=run_dir, root=runs_root, reason=protected[run_dir])
            )
            continue
        try:
            mtime = _mtime_utc(run_dir)
        except OSError:
            protected_runs.append(
                _set_result_item(kind="output_run", path=run_dir, root=runs_root, reason="mtime_unavailable")
            )
            continue
        if mtime >= cutoff:
            protected_runs.append(
                _set_result_item(kind="output_run", path=run_dir, root=runs_root, reason="within_keep_days")
            )
            continue
        if run_dir.parent != runs_root.resolve() or not _safe_child(run_dir, parent=runs_root):
            protected_runs.append(
                _set_result_item(kind="output_run", path=run_dir, root=runs_root, reason="unsafe_path")
            )
            continue
        delete_runs.append(_set_result_item(kind="output_run", path=run_dir, root=runs_root, reason="expired"))

    estimated = sum(int(item.get("estimated_bytes") or 0) for item in delete_runs)
    return {
        **base,
        "scanned_count": len(run_dirs),
        "protected_runs": protected_runs,
        "delete_runs": delete_runs,
        "estimated_bytes": estimated,
    }


def cleanup_output_runs_for_ids(
    *,
    runtime_root: Path,
    run_ids: list[str],
    confirm: bool = False,
    expected_plan_sha256: str | None = None,
    before_delete: Callable[[], None] | None = None,
    archive_binding_sha256: str | None = None,
    evidence_bytes: int = 0,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Exact archived-run subset only; never clean releases, caches or logs."""
    ids = set(run_ids)
    if (
        not ids
        or len(ids) != len(run_ids)
        or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) or name in {".", ".."} for name in ids)
    ):
        raise ValueError("explicit unique safe run IDs required")
    runtime = Path(runtime_root).absolute()

    def plan():
        full = _output_run_cleanup_plan(
            runtime_root=runtime, keep_days=30, keep_count=200, now=datetime.now(timezone.utc)
        )
        rows = [row for row in full["delete_runs"] if Path(row["path"]).name in ids]
        if {Path(row["path"]).name for row in rows} != ids:
            raise ValueError("selected run absent or retention protected")
        return {**full, "delete_runs": rows, "estimated_bytes": sum(row["estimated_bytes"] for row in rows)}

    def execute():
        current = plan()
        digest = _output_runs_plan_sha256(current)
        result = {
            "ok": True,
            "confirmed": confirm,
            "plan_sha256": digest,
            "delete_runs": current["delete_runs"],
            "deleted_paths": [],
            "operations": [],
        }
        if not confirm:
            return result
        if not expected_plan_sha256 or digest != expected_plan_sha256:
            raise ValueError("confirmed output run plan changed")
        if before_delete is None:
            raise ValueError("archive source validation required")
        remaining_evidence = before_delete()
        journal_budget = min(evidence_bytes, remaining_evidence) if type(remaining_evidence) is int else evidence_bytes
        if _output_runs_plan_sha256(plan()) != digest:
            raise ValueError("output run plan changed during validation")
        if not archive_binding_sha256 or not re.fullmatch("[0-9a-f]{64}", archive_binding_sha256):
            raise ValueError("archive binding required")
        if journal_budget < (len(run_ids) * 16384 + 4096):
            raise ValueError("retirement progress evidence budget")
        journal_dir = runtime / "output_shared" / "state" / "run_retirements"
        for parent in [runtime / "output_shared", runtime / "output_shared" / "state", journal_dir]:
            if parent.is_symlink():
                raise ValueError("unsafe retirement receipt directory")
            parent.mkdir(mode=0o700, exist_ok=True)
            # A prior failed attempt may have created an unsynced directory.
            fd = os.open(parent.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        key = hashlib.sha256((archive_binding_sha256 + digest).encode()).hexdigest()
        journal = journal_dir / (key + ".jsonl")
        result["receipt_path"] = str(journal)
        result["source_mutated"] = False
        result["source_deleted"] = False
        written = 0
        with journal.open("xb") as handle:
            os.chmod(journal, 0o600)

            def record(event):
                nonlocal written
                wire = (json.dumps(event, separators=(",", ":")) + "\n").encode()
                if written + len(wire) > journal_budget:
                    raise ValueError("progress evidence budget; inspect source receipt")
                handle.write(wire)
                handle.flush()
                os.fsync(handle.fileno())
                written += len(wire)

            record(
                {
                    "state": "started",
                    "archive_binding_sha256": archive_binding_sha256,
                    "plan_sha256": digest,
                    "run_ids": run_ids,
                }
            )
            fd = os.open(journal_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            for row in current["delete_runs"]:
                if deadline is not None and time.monotonic() >= deadline:
                    record({"state": "stopped", "reason": "deadline"})
                    result.update(ok=False, source_deleted=None)
                    break
                record({"state": "deleting", "path": row["path"]})
                operation = _delete_path_result(Path(row["path"]), kind="output_run")
                record({"state": "removed" if operation["ok"] else "failed", "operation": operation})
                result["operations"].append(operation)
                if not operation["ok"]:
                    result.update(ok=False, source_mutated=None, source_deleted=None)
                    break
                result["deleted_paths"].append(row["path"])
                result.update(source_mutated=True, source_deleted=True)
                if Path(row["path"]).exists():
                    result.update(ok=False, source_deleted=None)
                    break
            record(
                {
                    "state": "complete" if result["ok"] else "partial_or_unknown",
                    "deleted_paths": result["deleted_paths"],
                }
            )
        return result

    if not confirm:
        return execute()
    with single_instance_lock(
        runtime / "locks/upgrade.lock.guard", busy_message="run retirement requires idle upgrade transition"
    ):
        if (runtime / "locks/upgrade.lock").exists():
            raise ValueError("upgrade active")
        return execute()


def _runtime_log_cleanup_plan(
    *,
    runtime_root: Path,
    keep_days: int,
    now: datetime,
) -> dict[str, Any]:
    logs_root = runtime_root / "logs"
    keep_days_int = max(0, int(keep_days))
    cutoff = now - timedelta(days=keep_days_int)
    base = {
        "enabled": True,
        "root": str(logs_root),
        "root_exists": logs_root.exists() and logs_root.is_dir(),
        "keep_days": keep_days_int,
        "cutoff_utc": cutoff.isoformat(),
        "scanned_count": 0,
        "protected_logs": [],
        "delete_logs": [],
        "estimated_bytes": 0,
    }
    if not logs_root.exists() or not logs_root.is_dir():
        return base

    files = sorted(
        [item.resolve() for item in logs_root.iterdir() if item.is_file() and not item.is_symlink()],
        key=lambda item: (_mtime_utc(item), item.name),
        reverse=True,
    )
    delete_logs: list[dict[str, Any]] = []
    protected_logs: list[dict[str, Any]] = []
    for item in files:
        if item.suffix != ".log":
            protected_logs.append(_set_result_item(kind="runtime_log", path=item, root=logs_root, reason="non_log_file"))
            continue
        # shortcut: retain fixed service outputs until closed descriptors can be verified.
        if item.name.endswith((".out.log", ".err.log")):
            protected_logs.append(_set_result_item(kind="runtime_log", path=item, root=logs_root, reason="service_output_log"))
            continue
        try:
            mtime = _mtime_utc(item)
        except OSError:
            protected_logs.append(
                _set_result_item(kind="runtime_log", path=item, root=logs_root, reason="mtime_unavailable")
            )
            continue
        if mtime >= cutoff:
            protected_logs.append(
                _set_result_item(kind="runtime_log", path=item, root=logs_root, reason="within_keep_days")
            )
            continue
        if item.parent != logs_root.resolve() or not _safe_child(item, parent=logs_root):
            protected_logs.append(_set_result_item(kind="runtime_log", path=item, root=logs_root, reason="unsafe_path"))
            continue
        delete_logs.append(_set_result_item(kind="runtime_log", path=item, root=logs_root, reason="expired"))

    estimated = sum(int(item.get("estimated_bytes") or 0) for item in delete_logs)
    return {
        **base,
        "scanned_count": len(files),
        "protected_logs": protected_logs,
        "delete_logs": delete_logs,
        "estimated_bytes": estimated,
    }


def _output_runs_plan_sha256(payload: dict[str, Any]) -> str:
    rows = payload.get("delete_runs") if isinstance(payload, dict) else []
    normalized = [
        {
            "path": str(item.get("path") or ""),
            "estimated_bytes": int(item.get("estimated_bytes") or 0),
            "mtime_utc": item.get("mtime_utc"),
        }
        for item in rows or []
        if isinstance(item, dict)
    ]
    encoded = json.dumps(
        sorted(normalized, key=lambda item: item["path"]),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _cache_candidates(
    *,
    apps_root: Path,
    cleanup_downloads: bool,
    cleanup_pip_cache: bool,
    include_apt_cache: bool,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if cleanup_downloads:
        out.append({"kind": "downloads", "path": apps_root / "_downloads", "delete_mode": "tree"})
    if cleanup_pip_cache:
        out.append({"kind": "pip_cache", "path": Path.home() / ".cache" / "pip", "delete_mode": "tree"})
    if include_apt_cache:
        out.append({"kind": "apt_cache", "path": Path("/var/cache/apt/archives"), "delete_mode": "command"})
    return out


def _run_journal_vacuum(
    *,
    size: str,
    run_cmd: Callable[..., Any],
) -> dict[str, Any]:
    command = ["journalctl", f"--vacuum-size={size}"]
    try:
        proc = run_cmd(command, capture_output=True, text=True, timeout=120, check=False)
    except Exception as exc:
        return {"command": command, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "command": command,
        "ok": int(getattr(proc, "returncode", 1)) == 0,
        "returncode": int(getattr(proc, "returncode", 1)),
        "stdout": str(getattr(proc, "stdout", "") or "")[-2000:],
        "stderr": str(getattr(proc, "stderr", "") or "")[-2000:],
    }


def service_cleanup(
    *,
    repo_root: str | Path,
    releases_root: str | Path | None = None,
    runtime_root: str | Path | None = None,
    keep_releases: int = 2,
    include_apt_cache: bool = False,
    journal_vacuum_size: str | None = None,
    cleanup_downloads: bool = False,
    cleanup_pip_cache: bool = False,
    cleanup_output_runs: bool = False,
    output_runs_keep_days: int = 14,
    output_runs_keep_count: int = 200,
    cleanup_runtime_logs: bool = False,
    runtime_logs_keep_days: int = 14,
    expected_output_runs_plan_sha256: str | None = None,
    confirm: bool = False,
    run_cmd: Callable[..., Any] = subprocess.run,
    now: datetime | None = None,
) -> dict[str, Any]:
    arguments = locals()
    # Preserve early validation without creating a runtime lock for invalid roots.
    if not confirm or not Path(repo_root).expanduser().is_symlink():
        return _service_cleanup_under_transition_lock(**arguments)

    runtime = Path(runtime_root).expanduser().resolve() if runtime_root else Path("/var/lib/options-monitor")
    profile_path = runtime / "service.profile.json"
    if profile_path.is_file():
        try:
            loaded_profile = json.loads(profile_path.read_text(encoding="utf-8"))
        except Exception:
            loaded_profile = None
        if isinstance(loaded_profile, dict) and has_group_query_deployment(loaded_profile):
            repo_link = Path(repo_root).expanduser()
            releases = Path(releases_root).expanduser().resolve() if releases_root else _default_releases_root(repo_link)
            return {
                "schema_version": 1,
                "confirmed": True,
                "repo_root": str(repo_link),
                "releases_root": str(releases),
                "runtime_root": str(runtime) if runtime_root else None,
                "keep_releases": max(2, int(keep_releases or 2)),
                "ok": False,
                "status": GROUP_QUERY_REVIEW,
                "reason": GROUP_QUERY_REVIEW,
                "changed": False,
                "deleted_paths": [],
                "operations": [],
            }
    with ExitStack() as guard:
        try:
            guard_path = runtime / "locks/upgrade.lock.guard"
            guard.enter_context(single_instance_lock(
                guard_path,
                busy_message="service cleanup requires the upgrade/rollback transition guard",
            ))
            if guard_path.is_file():
                guard.enter_context(register_held_transition_guard(guard_path, runtime_root=runtime))
        except (AgentToolError, OSError) as exc:
            if isinstance(exc, AgentToolError) and exc.code != "RESOURCE_BUSY":
                raise
            repo_link = Path(repo_root).expanduser()
            releases = Path(releases_root).expanduser().resolve() if releases_root else _default_releases_root(repo_link)
            return {
                "schema_version": 1,
                "confirmed": True,
                "repo_root": str(repo_link),
                "releases_root": str(releases),
                "runtime_root": str(runtime) if runtime_root else None,
                "keep_releases": max(2, int(keep_releases or 2)),
                "ok": False,
                "status": "upgrade_locked" if isinstance(exc, AgentToolError) else "cleanup_failed",
                "reason": str(exc),
                "changed": False,
                "deleted_paths": [],
                "operations": [],
            }
        return _service_cleanup_under_transition_lock(**arguments)


def _service_cleanup_under_transition_lock(
    *,
    repo_root: str | Path,
    releases_root: str | Path | None = None,
    runtime_root: str | Path | None = None,
    keep_releases: int = 2,
    protected_releases: tuple[Path, ...] = (),
    include_apt_cache: bool = False,
    journal_vacuum_size: str | None = None,
    cleanup_downloads: bool = False,
    cleanup_pip_cache: bool = False,
    cleanup_output_runs: bool = False,
    output_runs_keep_days: int = 14,
    output_runs_keep_count: int = 200,
    cleanup_runtime_logs: bool = False,
    runtime_logs_keep_days: int = 14,
    expected_output_runs_plan_sha256: str | None = None,
    confirm: bool = False,
    run_cmd: Callable[..., Any] = subprocess.run,
    now: datetime | None = None,
) -> dict[str, Any]:
    repo_link = Path(repo_root).expanduser()
    releases = Path(releases_root).expanduser().resolve() if releases_root else _default_releases_root(repo_link)
    runtime = Path(runtime_root).expanduser().resolve() if runtime_root else None
    keep_count = max(2, int(keep_releases or 2))
    base = {
        "schema_version": 1,
        "confirmed": bool(confirm),
        "repo_root": str(repo_link),
        "releases_root": str(releases),
        "runtime_root": str(runtime) if runtime else None,
        "keep_releases": keep_count,
    }
    if not repo_link.is_symlink():
        return {
            **base,
            "ok": False,
            "status": "repo_root_not_symlink",
            "reason": "repo_root must be the current symlink path so the active release can be protected",
            "changed": False,
        }

    if runtime is not None:
        status_payload: dict[str, Any] | None = None
        status_file = runtime / "upgrade_status.json"
        if status_file.is_file():
            try:
                loaded_status = json.loads(status_file.read_text(encoding="utf-8"))
                if isinstance(loaded_status, dict):
                    status_payload = loaded_status
            except Exception:
                status_payload = None
        pending_entries = find_pending_upgrade_manifests(
            runtime,
            active_release_dir=repo_link.resolve(),
            upgrade_status=status_payload,
        )
        if pending_entries:
            pending_manifests = [
                f"{item['manifest_path']} ({item.get('state') or 'unknown'})"
                for item in pending_entries
            ]
            return {
                **base,
                "ok": False,
                "status": "pending_upgrade_recovery_required",
                "reason": "refusing cleanup while an unresolved upgrade manifest exists: " + "; ".join(pending_manifests),
                "pending_manifests": pending_manifests,
                "changed": False,
                "deleted_paths": [],
                "operations": [],
            }

    active_release = repo_link.resolve()
    releases_list = _release_dirs(releases)
    active_in_releases = any(path.resolve() == active_release for path in releases_list)
    if not active_in_releases:
        return {
            **base,
            "ok": False,
            "status": "active_release_not_under_releases_root",
            "active_release": str(active_release),
            "changed": False,
        }

    # Historical runtime/state containers remain operator-owned; never auto-delete them.
    retained_legacy = [
        path.resolve() for path in releases_list
        if not (path / "src/application/bot/runtime.py").is_file()
        or (path / "output_shared").exists() or (path / "output_shared").is_symlink()
    ]

    kept: list[Path] = [active_release]
    for release in releases_list:
        if release.resolve() == active_release:
            continue
        if len(kept) >= keep_count:
            break
        kept.append(release.resolve())
    kept.extend(path for path in retained_legacy if path not in kept)
    # Upgrade knows the actual predecessor; version ordering alone can miss it.
    protected = {path.resolve() for path in protected_releases}
    kept.extend(path.resolve() for path in releases_list if path.resolve() in protected and path.resolve() not in kept)
    kept_set = {path.resolve() for path in kept}
    delete_releases = [path for path in releases_list if path.resolve() not in kept_set]

    apps_root = repo_link.parent.resolve()
    cache_candidates = _cache_candidates(
        apps_root=apps_root,
        cleanup_downloads=cleanup_downloads,
        cleanup_pip_cache=cleanup_pip_cache,
        include_apt_cache=include_apt_cache,
    )
    cache_items: list[dict[str, Any]] = []
    for item in cache_candidates:
        path = Path(item["path"])
        cache_items.append(
            {
                **item,
                "path": str(path),
                "exists": path.exists(),
                "estimated_bytes": _path_size(path),
            }
        )

    release_items = [
        {"path": str(path), "version": path.name, "estimated_bytes": _path_size(path)}
        for path in delete_releases
    ]
    delete_legacy_plugin_stores, skipped_legacy_plugin_stores = _plan_legacy_plugin_store_cleanup(
        releases=releases,
        all_releases=releases_list,
        kept_set=kept_set,
        delete_releases=delete_releases,
    )
    runtime_now = now or datetime.now(timezone.utc)
    output_runs_cleanup = {"enabled": False}
    runtime_cleanup_root = runtime or repo_link.parent.resolve()
    if cleanup_output_runs:
        output_runs_cleanup = _output_run_cleanup_plan(
            runtime_root=runtime_cleanup_root,
            keep_days=output_runs_keep_days,
            keep_count=output_runs_keep_count,
            now=runtime_now,
        )
    runtime_logs_cleanup = {"enabled": False}
    if cleanup_runtime_logs:
        runtime_logs_cleanup = _runtime_log_cleanup_plan(
            runtime_root=runtime or repo_link.parent.resolve(),
            keep_days=runtime_logs_keep_days,
            now=runtime_now,
        )

    estimated = (
        sum(int(item["estimated_bytes"]) for item in release_items)
        + sum(int(item["estimated_bytes"]) for item in delete_legacy_plugin_stores)
        + sum(int(item["estimated_bytes"]) for item in cache_items)
        + int(output_runs_cleanup.get("estimated_bytes") or 0)
        + int(runtime_logs_cleanup.get("estimated_bytes") or 0)
    )
    deleted_paths: list[str] = []
    operations: list[dict[str, Any]] = []

    output_runs_plan_sha256 = _output_runs_plan_sha256(output_runs_cleanup)
    expected_plan_sha256 = str(expected_output_runs_plan_sha256 or "").strip().lower()
    if confirm and expected_plan_sha256 and expected_plan_sha256 != output_runs_plan_sha256:
        return {
            **base,
            "ok": False,
            "status": "output_runs_plan_changed",
            "reason": "current output-runs deletion plan does not match the confirmed preview",
            "changed": False,
            "output_runs_cleanup": output_runs_cleanup,
            "output_runs_plan_sha256": output_runs_plan_sha256,
            "expected_output_runs_plan_sha256": expected_plan_sha256,
            "deleted_paths": [],
            "operations": [],
        }

    if confirm:
        legacy_root = releases / ".om-plugins"
        paired_stores_by_release = {
            str(item["paired_release"]): Path(str(item["path"]))
            for item in delete_legacy_plugin_stores
            if item.get("kind") == "paired_release_plugin_store" and item.get("paired_release")
        }
        for path in delete_releases:
            if path.resolve() == active_release or path.resolve() in kept_set or not _safe_child(path, parent=releases):
                operations.append({"path": str(path), "ok": False, "skipped": True, "reason": "unsafe_release_path"})
                continue
            operation = _delete_path_result(path, kind="release")
            operations.append(operation)
            if operation.get("ok"):
                deleted_paths.append(str(path))
                paired_store = paired_stores_by_release.get(str(path))
                if (
                    paired_store is not None
                    and not legacy_root.is_symlink()
                    and not paired_store.is_symlink()
                    and _safe_child(paired_store, parent=legacy_root)
                    and not _legacy_store_contains_group_query_bot(paired_store)
                ):
                    store_op = _delete_path_result(paired_store, kind="paired_release_plugin_store")
                    operations.append(store_op)
                    if store_op.get("ok"):
                        deleted_paths.append(str(paired_store))
        for item in delete_legacy_plugin_stores:
            if item.get("kind") != "orphan_legacy_plugin_store":
                continue
            orphan_path = Path(str(item["path"]))
            if (
                legacy_root.is_symlink()
                or orphan_path.is_symlink()
                or not _safe_child(orphan_path, parent=legacy_root)
                or _legacy_store_contains_group_query_bot(orphan_path)
            ):
                operations.append(
                    {
                        "path": str(orphan_path),
                        "ok": False,
                        "skipped": True,
                        "reason": "unsafe_legacy_plugin_store_path",
                        "kind": "orphan_legacy_plugin_store",
                    }
                )
                continue
            orphan_op = _delete_path_result(orphan_path, kind="orphan_legacy_plugin_store")
            operations.append(orphan_op)
            if orphan_op.get("ok"):
                deleted_paths.append(str(orphan_path))
        if (
            legacy_root.exists()
            and not legacy_root.is_symlink()
            and legacy_root.is_dir()
            and _safe_child(legacy_root, parent=releases)
        ):
            try:
                if not any(legacy_root.iterdir()):
                    legacy_root.rmdir()
                    operations.append(
                        {
                            "path": str(legacy_root),
                            "kind": "legacy_plugin_store_root",
                            "ok": True,
                            "freed_bytes": 0,
                        }
                    )
                    deleted_paths.append(str(legacy_root))
            except OSError as exc:
                operations.append(
                    {
                        "path": str(legacy_root),
                        "kind": "legacy_plugin_store_root",
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                        "freed_bytes": 0,
                    }
                )
        for item in cache_items:
            path = Path(str(item["path"]))
            if not item.get("exists"):
                continue
            if item.get("kind") == "apt_cache":
                before_bytes = _path_size(path)
                command = ["apt-get", "clean"]
                try:
                    result = run_cmd(command, capture_output=True, text=True, timeout=120, check=False)
                except Exception as exc:
                    operations.append(
                        {
                            "kind": "apt_cache",
                            "command": command,
                            "ok": False,
                            "error": f"{type(exc).__name__}: {exc}",
                            "before_bytes": before_bytes,
                            "after_bytes": _path_size(path),
                            "freed_bytes": 0,
                        }
                    )
                    continue
                after_bytes = _path_size(path)
                operations.append(
                    {
                        "kind": "apt_cache",
                        "command": command,
                        "ok": int(getattr(result, "returncode", 1)) == 0,
                        "returncode": int(getattr(result, "returncode", 1)),
                        "stdout": str(getattr(result, "stdout", "") or "")[-2000:],
                        "stderr": str(getattr(result, "stderr", "") or "")[-2000:],
                        "before_bytes": before_bytes,
                        "after_bytes": after_bytes,
                        "freed_bytes": max(0, before_bytes - after_bytes),
                    }
                )
                if int(getattr(result, "returncode", 1)) == 0:
                    deleted_paths.append(str(path))
                continue
            if item.get("kind") == "downloads" and not _safe_child(path, parent=apps_root):
                operations.append({"path": str(path), "ok": False, "skipped": True, "reason": "unsafe_cache_path"})
                continue
            operation = _delete_path_result(path, kind=str(item.get("kind") or "cache"))
            operations.append(operation)
            if operation.get("ok"):
                deleted_paths.append(str(path))
        if cleanup_output_runs:
            try:
                output_runs_cleanup = _output_run_cleanup_plan(
                    runtime_root=runtime_cleanup_root,
                    keep_days=output_runs_keep_days,
                    keep_count=output_runs_keep_count,
                    now=runtime_now,
                )
                current_plan_sha256 = _output_runs_plan_sha256(output_runs_cleanup)
                if expected_plan_sha256 and current_plan_sha256 != expected_plan_sha256:
                    operations.append(
                        {
                            "ok": False,
                            "skipped": True,
                            "reason": "output_runs_plan_changed",
                            "kind": "output_run_cleanup",
                            "expected_output_runs_plan_sha256": expected_plan_sha256,
                            "output_runs_plan_sha256": current_plan_sha256,
                        }
                    )
                    output_runs_cleanup["plan_sha256"] = current_plan_sha256
                    raise _OutputRunsPlanChanged
                for item in output_runs_cleanup.get("delete_runs") or []:
                    path = Path(str(item.get("path") or ""))
                    runs_root = Path(str(output_runs_cleanup.get("root") or ""))
                    if not path.exists():
                        operations.append(
                            {
                                "path": str(path),
                                "ok": False,
                                "skipped": True,
                                "reason": "missing",
                                "kind": "output_run",
                            }
                        )
                        continue
                    if path.parent != runs_root.resolve() or not _safe_child(path, parent=runs_root):
                        operations.append(
                            {
                                "path": str(path),
                                "ok": False,
                                "skipped": True,
                                "reason": "unsafe_output_run_path",
                                "kind": "output_run",
                            }
                        )
                        continue
                    operation = _delete_path_result(path, kind="output_run")
                    operations.append(operation)
                    if operation.get("ok"):
                        deleted_paths.append(str(path))
            except _OutputRunsPlanChanged:
                pass
            except OSError as exc:
                operations.append(
                    {
                        "ok": False,
                        "skipped": True,
                        "reason": "output_runs_plan_failed",
                        "error": f"{type(exc).__name__}: {exc}",
                        "kind": "output_run_cleanup",
                    }
                )
        for item in runtime_logs_cleanup.get("delete_logs") or []:
            path = Path(str(item.get("path") or ""))
            logs_root = Path(str(runtime_logs_cleanup.get("root") or ""))
            if not path.exists():
                operations.append({"path": str(path), "ok": False, "skipped": True, "reason": "missing", "kind": "runtime_log"})
                continue
            if path.parent != logs_root.resolve() or path.suffix != ".log" or not _safe_child(path, parent=logs_root):
                operations.append(
                    {"path": str(path), "ok": False, "skipped": True, "reason": "unsafe_runtime_log_path", "kind": "runtime_log"}
                )
                continue
            operation = _delete_path_result(path, kind="runtime_log")
            operations.append(operation)
            if operation.get("ok"):
                deleted_paths.append(str(path))
        if journal_vacuum_size:
            operations.append({"kind": "journal", **_run_journal_vacuum(size=journal_vacuum_size, run_cmd=run_cmd)})

    unsafe_roots = [
        "output_shared",
        "output_accounts",
        "option_positions.sqlite3",
        "trade_events",
        "audit",
        "locks",
        "runtime config",
        "user overlay config",
        "active release",
        "rollback release",
        "unrecognized historical release runtime",
    ]
    failures = [
        item
        for item in operations
        if item.get("ok") is False and str(item.get("reason") or "") != "missing"
    ]
    freed_bytes = sum(max(0, int(item.get("freed_bytes") or 0)) for item in operations if item.get("ok"))
    successful_journal = any(item.get("kind") == "journal" and item.get("ok") for item in operations)
    changed = bool(confirm and (deleted_paths or successful_journal))
    status = "dry_run"
    if confirm and failures:
        status = "partial_failure" if changed else "cleanup_failed"
    elif confirm:
        status = "cleaned"

    return {
        **base,
        "ok": not failures,
        "status": status,
        "changed": changed,
        "active_release": str(active_release),
        "kept_releases": [{"path": str(path), "version": path.name} for path in kept],
        "retained_legacy_releases": [{"path": str(path), "version": path.name} for path in retained_legacy],
        "delete_releases": release_items,
        "delete_legacy_plugin_stores": delete_legacy_plugin_stores,
        "skipped_legacy_plugin_stores": skipped_legacy_plugin_stores,
        "cache_dirs": cache_items,
        "output_runs_cleanup": output_runs_cleanup,
        "output_runs_plan_sha256": _output_runs_plan_sha256(output_runs_cleanup),
        "expected_output_runs_plan_sha256": expected_plan_sha256 or None,
        "runtime_logs_cleanup": runtime_logs_cleanup,
        "journal_vacuum_size": journal_vacuum_size,
        "estimated_freed_bytes": estimated,
        "freed_bytes": freed_bytes if confirm else 0,
        "failure_count": len(failures),
        "failures": failures,
        "deleted_paths": deleted_paths,
        "operations": operations,
        "protected": unsafe_roots,
    }


__all__ = ["service_cleanup"]


class _OutputRunsPlanChanged(Exception):
    pass
