from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from src.application.service_deploy import (
    GROUP_QUERY_REVIEW,
    has_group_query_deployment,
    is_group_query_unit,
    _systemd_properties,
    SECRET_CREDENTIAL_DROPIN,
    load_service_profile,
    render_service_bundle_from_profile as _expected_bundle_from_profile,
    _bundle_profile,
    _service_names_from_profile,
    managed_systemd_unit_names,
)
from domain.storage.json_io import atomic_write_private_json


SYSTEMD_REQUIRED_MAINTENANCE_UNITS = (
    "options-monitor-projection-verify.timer",
)
LAUNCHD_REQUIRED_MAINTENANCE_UNITS = (
    "com.options-monitor.projection-verify",)
SYSTEMD_MANAGED_DROPIN_KINDS = frozenset(
    {"systemd_dropin", "systemd_secret_dropin"}
)
SERVICE_ACTIVATION_POLICY_ENSURE_ACTIVE = "ensure-active"
SERVICE_ACTIVATION_POLICY_PRESERVE_EXISTING = "preserve-existing"
SERVICE_ACTIVATION_POLICIES = frozenset(
    {
        SERVICE_ACTIVATION_POLICY_ENSURE_ACTIVE,
        SERVICE_ACTIVATION_POLICY_PRESERVE_EXISTING,
    }
)
def normalize_service_activation_policy(value: str | None) -> str:
    policy = str(value or SERVICE_ACTIVATION_POLICY_ENSURE_ACTIVE).strip().lower()
    if policy not in SERVICE_ACTIVATION_POLICIES:
        raise ValueError(
            "service_activation_policy_invalid: expected one of "
            f"{sorted(SERVICE_ACTIVATION_POLICIES)}, got {value!r}"
        )
    return policy


def _normalize_preserved_activation_states(
    value: dict[str, Any] | None,
) -> dict[str, dict[str, str]]:
    raw_states = value if isinstance(value, dict) else {}
    out: dict[str, dict[str, str]] = {}
    for raw_name, raw_state in raw_states.items():
        name = str(raw_name or "").strip()
        if name.startswith("com.options-monitor.") and isinstance(raw_state, dict):
            if raw_state.get("state") in {"absent", "running", "loaded-idle", "loaded-not-running"} and isinstance(raw_state.get("enabled"), bool):
                out[name] = {"state": raw_state["state"], "enabled": raw_state["enabled"]}
            continue
        if not name.endswith(".timer") or not isinstance(raw_state, dict):
            continue
        state = {
            key: str(raw_state.get(key) or "").strip().lower()
            for key in ("activation_state", "active_state")
            if str(raw_state.get(key) or "").strip()
        }
        if state:
            out[name] = state
    return dict(sorted(out.items()))


def service_drift(
    *,
    repo_root: str | Path | None = None,
    runtime_root: str | Path | None = None,
    profile_path: str | Path | None = None,
    profile: dict[str, Any] | None = None,
    confirm: bool = False,
    systemd_unit_root: str | Path | None = None,
    managed_root_uid: int = 0,
    managed_root_gid: int = 0,
    activation_policy: str = SERVICE_ACTIVATION_POLICY_ENSURE_ACTIVE,
    preserved_activation_states: dict[str, Any] | None = None,
    run_cmd: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Compare current-release expected services with profile and installed unit files.

    Dry-run is the default. Confirmed apply writes missing or changed unit files
    and profile-owned support files, repairs expected timer and credential
    activation, retires extra managed assets, and refreshes the service profile.
    Long-running expected services are not enabled or restarted here. Upgrade
    orchestration may explicitly preserve the activation state of pre-existing
    systemd timers; direct drift repair remains strict by default.
    """

    normalized_activation_policy = normalize_service_activation_policy(
        activation_policy
    )
    initial = _load_profile_and_paths(
        repo_root=repo_root,
        runtime_root=runtime_root,
        profile_path=profile_path,
        profile=profile,
        systemd_unit_root=systemd_unit_root,
        managed_root_uid=managed_root_uid,
        managed_root_gid=managed_root_gid,
    )
    command_runner = run_cmd or subprocess.run
    initial["run_cmd"] = command_runner
    initial["run_cmd_injected"] = run_cmd is not None
    initial["activation_policy"] = normalized_activation_policy
    initial["preserved_activation_states"] = _normalize_preserved_activation_states(
        preserved_activation_states
    )
    before = _build_drift(initial)
    operations: list[dict[str, Any]] = []
    apply_errors: list[str] = []
    changed = False

    if confirm and before.get("supported"):
        apply_result = _apply_service_drift(initial, before=before, operations=operations, run_cmd=command_runner)
        changed = bool(apply_result.get("changed"))
        apply_errors = [str(item) for item in apply_result.get("errors") or []]
        after = _build_drift(initial)
        out = {
            **after,
            "before": before,
            "confirmed": True,
            "changed": changed,
            "operations": operations,
            "apply_errors": apply_errors,
            "applied": apply_result,
        }
        if apply_errors:
            summary_raw = out.get("summary")
            summary = summary_raw if isinstance(summary_raw, dict) else {}
            out["summary"] = _summary_with_apply_errors(summary, apply_errors)
        return out

    return {
        **before,
        "confirmed": bool(confirm),
        "changed": False,
        "operations": operations,
        "apply_errors": apply_errors,
    }


def export_service_drift(path: str | Path, data: dict[str, Any]) -> None:
    """Write an explicitly requested private copy of the complete drift result."""
    atomic_write_private_json(Path(path).expanduser(), data)


def service_drift_status(
    *,
    repo_root: str | Path | None = None,
    runtime_root: str | Path | None = None,
    profile_path: str | Path | None = None,
    profile: dict[str, Any] | None = None,
    systemd_unit_root: str | Path | None = None,
    managed_root_uid: int = 0,
    managed_root_gid: int = 0,
) -> dict[str, Any]:
    try:
        return service_drift(
            repo_root=repo_root,
            runtime_root=runtime_root,
            profile_path=profile_path,
            profile=profile,
            confirm=False,
            systemd_unit_root=systemd_unit_root,
            managed_root_uid=managed_root_uid,
            managed_root_gid=managed_root_gid,
        )
    except Exception as exc:
        return {
            "checked": False,
            "supported": False,
            "reason": "service_drift_check_failed",
            "error": f"{type(exc).__name__}: {exc}",
            "activation_unknown_units": [],
            "summary": {
                "ok": False,
                "status": "error",
                "error_count": 1,
                "warning_count": 0,
                "missing_required_units": [],
                "activation_unknown_count": 0,
            },
        }








































def _load_profile_and_paths(
    *,
    repo_root: str | Path | None,
    runtime_root: str | Path | None,
    profile_path: str | Path | None,
    profile: dict[str, Any] | None,
    systemd_unit_root: str | Path | None,
    managed_root_uid: int,
    managed_root_gid: int,
) -> dict[str, Any]:
    loaded_profile = dict(profile) if profile is not None else {}
    runtime = Path(runtime_root or loaded_profile.get("runtime_root") or "/var/lib/options-monitor").expanduser()
    profile_file = Path(profile_path).expanduser() if profile_path else runtime / "service.profile.json"
    persisted_profile = (
        load_service_profile(profile_file)
        if profile_file.exists()
        else {}
    )
    if profile is None and persisted_profile:
        loaded_profile = dict(persisted_profile)
        if runtime_root is None and loaded_profile.get("runtime_root"):
            runtime = Path(str(loaded_profile["runtime_root"])).expanduser()
    repo = Path(repo_root or loaded_profile.get("repo_root") or Path.cwd()).expanduser()
    provider = str(loaded_profile.get("service_provider") or loaded_profile.get("provider") or "").strip().lower()
    unit_root_raw = (
        systemd_unit_root
        or loaded_profile.get("systemd_unit_root")
        or os.environ.get("OM_SYSTEMD_UNIT_ROOT")
        or "/etc/systemd/system"
    )
    return {
        "profile": loaded_profile,
        "profile_on_disk": persisted_profile,
        "profile_path": profile_file,
        "repo_root": repo,
        "runtime_root": runtime,
        "provider": provider,
        "systemd_unit_root": Path(unit_root_raw).expanduser(),
        "managed_root_uid": int(managed_root_uid),
        "managed_root_gid": int(managed_root_gid),
    }




def _activation_preservation_status(
    *,
    ctx: dict[str, Any],
    expected_files: dict[str, dict[str, Any]],
    activation_states: dict[str, str],
    active_states: dict[str, str],
) -> tuple[list[str], list[str]]:
    if (
        ctx.get("activation_policy")
        != SERVICE_ACTIVATION_POLICY_PRESERVE_EXISTING
    ):
        return [], []
    snapshot = _normalize_preserved_activation_states(
        ctx.get("preserved_activation_states")
    )
    preserved: list[str] = []
    conflicts: list[str] = []
    for name, expected_state in snapshot.items():
        if name not in expected_files:
            continue
        expected_activation = str(
            expected_state.get("activation_state") or ""
        ).strip()
        expected_active = str(expected_state.get("active_state") or "").strip()
        if (
            expected_activation not in {"disabled", "masked"}
            and expected_active != "inactive"
        ):
            continue
        preserved.append(name)
        current_activation = activation_states.get(name)
        current_active = active_states.get(name)
        if current_activation is None and current_active is None:
            continue
        if (
            expected_activation and current_activation != expected_activation
        ) or (
            expected_active and current_active != expected_active
        ):
            conflicts.append(name)
    return sorted(preserved), sorted(conflicts)


def _build_drift(ctx: dict[str, Any]) -> dict[str, Any]:
    profile = ctx["profile"]
    persisted_profile = ctx.get("profile_on_disk")
    if not isinstance(persisted_profile, dict):
        persisted_profile = profile
    provider = str(ctx["provider"] or "").strip().lower()
    if has_group_query_deployment(profile) or has_group_query_deployment(persisted_profile):
        return {
            "checked": True, "supported": False, "reason": GROUP_QUERY_REVIEW,
            "provider": provider, "profile_path": str(ctx["profile_path"]),
            "summary": {"ok": False, "status": GROUP_QUERY_REVIEW, "error_count": 1, "warning_count": 0},
        }
    if provider not in {"systemd", "launchd"}:
        return {
            "checked": False,
            "supported": False,
            "reason": "unsupported_service_provider" if provider else "service_profile_missing",
            "provider": provider or None,
            "profile_path": str(ctx["profile_path"]),
            "repo_root": str(ctx["repo_root"]),
            "runtime_root": str(ctx["runtime_root"]),
            "activation_policy": ctx.get("activation_policy"),
            "preserved_activation_states": ctx.get(
                "preserved_activation_states", {}
            ),
            "activation_unknown_units": [],
            "summary": {
                "ok": True, "status": "skipped", "error_count": 0,
                "warning_count": 0, "activation_unknown_count": 0,
            },
        }

    if (
        isinstance(profile.get("services"), list)
        and not profile.get("services")
        and not any(
            isinstance(profile.get(key), dict) and profile[key].get("enabled")
            for key in ("feishu_ws", "wechat_clawbot")
        )
    ):
        return {
            "checked": True,
            "supported": True,
            "reason": "service_profile_has_no_services",
            "provider": provider,
            "profile_path": str(ctx["profile_path"]),
            "repo_root": str(ctx["repo_root"]),
            "runtime_root": str(ctx["runtime_root"]),
            "systemd_unit_root": str(ctx["systemd_unit_root"]) if provider == "systemd" else None,
            "expected_services": [],
            "profile_services": [],
            "installed_units": [],
            "missing_profile_units": [],
            "missing_installed_units": [],
            "extra_profile_units": [],
            "extra_installed_units": [],
            "mismatched_units": [],
            "expected_managed_files": [],
            "installed_managed_files": [],
            "missing_managed_files": [],
            "extra_managed_files": [],
            "mismatched_managed_files": [],
            "mode_mismatched_managed_files": [],
            "activation_states": {},
            "active_states": {},
            "execution_states": {},
            "observed_activation_drift_units": [],
            "activation_drift_units": [],
            "activation_unknown_units": [],
            "preserved_activation_units": [],
            "activation_preservation_conflicts": [],
            "execution_drift_units": [],
            "required_units": [],
            "missing_required_units": [],
            "profile_content_changed": False,
            "activation_policy": ctx.get("activation_policy"),
            "preserved_activation_states": ctx.get(
                "preserved_activation_states", {}
            ),
            "manual_actions": [],
            "summary": {
                "ok": True,
                "status": "skipped",
                "error_count": 0,
                "warning_count": 0,
                "activation_unknown_count": 0,
            },
        }
    effective_profile = profile
    ctx["effective_profile"] = effective_profile
    bundle = _expected_bundle_from_profile(
        effective_profile,
        provider=provider,
        repo_root=ctx["repo_root"],
        runtime_root=ctx["runtime_root"],
    )
    compatibility_warnings_raw = bundle.get("compatibility_warnings")
    compatibility_warnings: list[dict[str, Any]] = []
    if isinstance(compatibility_warnings_raw, list):
        compatibility_warnings.extend(
            dict(item)
            for item in compatibility_warnings_raw
            if isinstance(item, dict)
        )
    expected_files = _expected_install_files(bundle, provider=provider)
    expected_managed_files = _expected_managed_files(bundle, provider=provider)
    installed_managed_files = _installed_managed_files(
        provider=provider,
        expected_files=expected_managed_files,
        ctx=ctx,
    )
    external_opend_units = sorted(set(effective_profile.get("external_opend_units", [])))
    external_dropin_dirs = {f"{name}.d" for name in external_opend_units}
    installed_managed_files = [
        path for path in installed_managed_files if Path(path).parent.name not in external_dropin_dirs
    ]
    expected_services = _service_names_from_profile(_bundle_profile(bundle))
    profile_services = _service_names_from_profile(persisted_profile)
    installed_units = _installed_units(provider=provider, expected_files=expected_files, ctx=ctx)
    if provider == "systemd" and not ctx.get("run_cmd_injected") and _live_systemctl_enabled(ctx):
        installed = set(installed_units)
        probe_units = [
            name for name in sorted(expected_files)
            if name in installed and name.endswith(".timer")
        ]
        ctx = {**ctx, "systemd_properties": _systemd_properties(probe_units)}
    missing_profile_units = sorted(set(expected_services) - set(profile_services))
    extra_profile_units = sorted(set(profile_services) - set(expected_services))
    missing_installed_units = sorted(set(expected_files) - set(installed_units))
    extra_installed_units = sorted(set(installed_units) - set(expected_files) - set(external_opend_units))
    accounts = profile.get("accounts")
    extra_managed_units = (
        sorted(set(extra_installed_units) & managed_systemd_unit_names(
            accounts=accounts if isinstance(accounts, list) else [],
        ))
        if provider == "systemd" else extra_installed_units
    )
    extra_managed_files = sorted(
        set(installed_managed_files) - set(expected_managed_files)
    )
    mismatched_units = _mismatched_units(provider=provider, expected_files=expected_files, ctx=ctx)
    (
        missing_managed_files,
        mismatched_managed_files,
        mode_mismatched_managed_files,
    ) = _managed_file_status(
        provider=provider,
        expected_files=expected_managed_files,
        ctx=ctx,
    )
    activation_states = _activation_states(
        provider=provider,
        expected_files=expected_files,
        installed_units=installed_units,
        ctx=ctx,
    )
    active_states = _active_states(
        provider=provider,
        expected_files=expected_files,
        installed_units=installed_units,
        ctx=ctx,
    )
    execution_states: dict[str, str] = {}
    observed_activation_drift_units = sorted(
        name
        for name in set(activation_states) | set(active_states)
        if activation_states.get(name) in {"disabled", "masked"}
        or active_states.get(name) in {"inactive", "failed", "deactivating"}
    )
    activation_unknown_units = sorted(
        name
        for name in set(activation_states) | set(active_states)
        if activation_states.get(name) == "unknown"
        or active_states.get(name) == "unknown"
    )
    (
        preserved_activation_units,
        activation_preservation_conflicts,
    ) = _activation_preservation_status(
        ctx=ctx,
        expected_files=expected_files,
        activation_states=activation_states,
        active_states=active_states,
    )
    activation_drift_units = sorted(
        set(observed_activation_drift_units) - set(preserved_activation_units)
        - set(activation_unknown_units)
    )
    execution_drift_units = sorted(
        name
        for name, state in execution_states.items()
        if state != "success"
    )
    required_units = _required_units(provider, expected_services)
    missing_required_units = sorted(
        unit
        for unit in required_units
        if unit in set(missing_profile_units) or unit in set(missing_installed_units)
    )
    profile_content_changed = _profile_content_changed(persisted_profile, bundle)
    manual_actions = _manual_actions(
        provider=provider,
        expected_files=expected_files,
        missing_installed_units=missing_installed_units,
        mismatched_units=mismatched_units,
        activation_drift_units=activation_drift_units,
        activation_unknown_units=activation_unknown_units,
        activation_preservation_conflicts=activation_preservation_conflicts,
        execution_drift_units=execution_drift_units,
        extra_installed_units=extra_installed_units,
        extra_managed_files=extra_managed_files,
        missing_managed_files=missing_managed_files,
        mismatched_managed_files=mismatched_managed_files,
        mode_mismatched_managed_files=mode_mismatched_managed_files,
        profile_path=ctx["profile_path"],
    )
    summary = _drift_summary(
        expected_services=expected_services,
        missing_required_units=missing_required_units,
        missing_profile_units=missing_profile_units,
        missing_installed_units=missing_installed_units,
        extra_profile_units=extra_profile_units,
        extra_installed_units=extra_installed_units,
        extra_managed_units=extra_managed_units,
        extra_managed_files=extra_managed_files,
        mismatched_units=mismatched_units,
        missing_managed_files=missing_managed_files,
        mismatched_managed_files=mismatched_managed_files,
        mode_mismatched_managed_files=mode_mismatched_managed_files,
        activation_drift_units=activation_drift_units,
        activation_unknown_units=activation_unknown_units,
        preserved_activation_units=preserved_activation_units,
        activation_preservation_conflicts=activation_preservation_conflicts,
        execution_drift_units=execution_drift_units,
        profile_content_changed=profile_content_changed,
        compatibility_warning_count=len(compatibility_warnings),
    )
    return {
        "checked": True,
        "supported": True,
        "provider": provider,
        "profile_path": str(ctx["profile_path"]),
        "repo_root": str(ctx["repo_root"]),
        "runtime_root": str(ctx["runtime_root"]),
        "systemd_unit_root": str(ctx["systemd_unit_root"]) if provider == "systemd" else None,
        "expected_services": expected_services,
        "profile_services": profile_services,
        "installed_units": installed_units,
        "missing_profile_units": missing_profile_units,
        "missing_installed_units": missing_installed_units,
        "extra_profile_units": extra_profile_units,
        "extra_installed_units": extra_installed_units,
        "external_opend_units": external_opend_units,
        "extra_managed_units": extra_managed_units,
        "mismatched_units": mismatched_units,
        "expected_managed_files": sorted(expected_managed_files),
        "installed_managed_files": installed_managed_files,
        "missing_managed_files": missing_managed_files,
        "extra_managed_files": extra_managed_files,
        "mismatched_managed_files": mismatched_managed_files,
        "mode_mismatched_managed_files": mode_mismatched_managed_files,
        "activation_states": activation_states,
        "active_states": active_states,
        "execution_states": execution_states,
        "observed_activation_drift_units": observed_activation_drift_units,
        "activation_drift_units": activation_drift_units,
        "activation_unknown_units": activation_unknown_units,
        "preserved_activation_units": preserved_activation_units,
        "activation_preservation_conflicts": activation_preservation_conflicts,
        "execution_drift_units": execution_drift_units,
        "required_units": required_units,
        "missing_required_units": missing_required_units,
        "profile_content_changed": profile_content_changed,
        "activation_policy": ctx.get("activation_policy"),
        "preserved_activation_states": ctx.get(
            "preserved_activation_states", {}
        ),
        "compatibility_warnings": compatibility_warnings,
        "manual_actions": manual_actions,
        "summary": summary,
    }


def _expected_profile_content(bundle: dict[str, Any]) -> str:
    for item in bundle.get("files", []):
        if isinstance(item, dict) and item.get("kind") == "service_profile":
            return str(item.get("content") or "")
    return ""


def _expected_install_files(bundle: dict[str, Any], *, provider: str) -> dict[str, dict[str, Any]]:
    kinds = {"systemd_service", "systemd_timer"} if provider == "systemd" else {"launchd_plist"}
    out: dict[str, dict[str, Any]] = {}
    for item in bundle.get("files", []):
        if not isinstance(item, dict) or item.get("kind") not in kinds:
            continue
        name = _service_name_for_file(item, provider=provider)
        if name:
            out[name] = item
    return out


def _expected_managed_files(bundle: dict[str, Any], *, provider: str) -> dict[str, dict[str, Any]]:
    if provider != "systemd":
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in bundle.get("files", []):
        if not isinstance(item, dict) or item.get("kind") not in {
            *SYSTEMD_MANAGED_DROPIN_KINDS,
            "systemd_executable",
        }:
            continue
        install_path = str(item.get("install_path") or "").strip()
        if install_path:
            out[install_path] = item
    return out


def _installed_managed_files(
    *,
    provider: str,
    expected_files: dict[str, dict[str, Any]],
    ctx: dict[str, Any],
) -> list[str]:
    if provider != "systemd":
        return []
    installed = {
        key
        for key, item in expected_files.items()
        if _install_path(item, provider=provider, ctx=ctx).is_file()
    }
    root = Path(ctx["systemd_unit_root"])
    if root.exists():
        for path in root.glob(f"options-monitor-*.service.d/{SECRET_CREDENTIAL_DROPIN}"):
            if is_group_query_unit(path.parent.name) or not path.is_file():
                continue
            relative = path.relative_to(root)
            installed.add(str(Path("/etc/systemd/system") / relative))
    return sorted(installed)


def _service_name_for_file(item: dict[str, Any], *, provider: str) -> str:
    if provider == "systemd":
        return Path(str(item.get("install_path") or item.get("relative_path") or "")).name
    install_path = str(item.get("install_path") or "")
    return Path(install_path).name.removesuffix(".plist")


def _installed_units(*, provider: str, expected_files: dict[str, dict[str, Any]], ctx: dict[str, Any]) -> list[str]:
    if provider == "systemd":
        root = Path(ctx["systemd_unit_root"])
        names = {
            path.name for path in root.glob("options-monitor*")
            if path.suffix in {".service", ".timer"} and path.is_file() and not is_group_query_unit(path.name)
        } if root.exists() else set()
        for name, item in expected_files.items():
            if _install_path(item, provider=provider, ctx=ctx).exists():
                names.add(name)
        return sorted(names)
    names: set[str] = set()
    for name, item in expected_files.items():
        if _install_path(item, provider=provider, ctx=ctx).exists():
            names.add(name)
    return sorted(names)


def _install_path(item: dict[str, Any], *, provider: str, ctx: dict[str, Any]) -> Path:
    raw = Path(str(item.get("install_path") or "")).expanduser()
    if provider == "systemd":
        if item.get("kind") == "systemd_executable":
            return raw
        if item.get("kind") in SYSTEMD_MANAGED_DROPIN_KINDS:
            live_root = Path("/etc/systemd/system")
            try:
                relative = raw.relative_to(live_root)
            except ValueError:
                return raw
            return Path(ctx["systemd_unit_root"]) / relative
        return Path(ctx["systemd_unit_root"]) / raw.name
    return raw


def _managed_path_from_key(key: str, *, ctx: dict[str, Any]) -> Path:
    raw = Path(key).expanduser()
    live_root = Path("/etc/systemd/system")
    try:
        relative = raw.relative_to(live_root)
    except ValueError:
        return raw
    return Path(ctx["systemd_unit_root"]) / relative


def _mismatched_units(*, provider: str, expected_files: dict[str, dict[str, Any]], ctx: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for name, item in expected_files.items():
        path = _install_path(item, provider=provider, ctx=ctx)
        if not path.exists() or not path.is_file():
            continue
        try:
            actual = path.read_text(encoding="utf-8")
        except Exception:
            continue
        if actual != str(item.get("content") or ""):
            out.append(name)
    return sorted(out)


def _managed_file_status(
    *,
    provider: str,
    expected_files: dict[str, dict[str, Any]],
    ctx: dict[str, Any],
) -> tuple[list[str], list[str], list[str]]:
    missing: list[str] = []
    mismatched: list[str] = []
    mode_mismatched: list[str] = []
    for key, item in expected_files.items():
        path = _install_path(item, provider=provider, ctx=ctx)
        has_expected_owner = (
            item.get("owner_uid") is not None
            or item.get("owner_gid") is not None
        )
        if has_expected_owner and path.is_symlink():
            mode_mismatched.append(key)
            continue
        if not path.exists() or not path.is_file():
            missing.append(key)
            continue
        try:
            actual = path.read_text(encoding="utf-8")
        except Exception:
            mismatched.append(key)
            continue
        if actual != str(item.get("content") or ""):
            mismatched.append(key)
        expected_mode = item.get("mode")
        expected_owner_uid = item.get("owner_uid")
        expected_owner_gid = item.get("owner_gid")
        if expected_owner_uid == 0:
            expected_owner_uid = int(ctx.get("managed_root_uid", 0))
        if expected_owner_gid == 0:
            expected_owner_gid = int(ctx.get("managed_root_gid", 0))
        if (
            expected_mode is not None
            or expected_owner_uid is not None
            or expected_owner_gid is not None
        ):
            try:
                metadata = path.stat()
            except OSError:
                mode_mismatched.append(key)
            else:
                if (
                    (
                        expected_mode is not None
                        and (metadata.st_mode & 0o777) != int(expected_mode)
                    )
                    or (expected_owner_uid is not None and metadata.st_uid != int(expected_owner_uid))
                    or (expected_owner_gid is not None and metadata.st_gid != int(expected_owner_gid))
                ):
                    mode_mismatched.append(key)
    return sorted(missing), sorted(mismatched), sorted(mode_mismatched)


def _activation_states(
    *,
    provider: str,
    expected_files: dict[str, dict[str, Any]],
    installed_units: list[str],
    ctx: dict[str, Any],
) -> dict[str, str]:
    if provider != "systemd" or not _live_systemctl_enabled(ctx):
        return {}
    installed = set(installed_units)
    states: dict[str, str] = {}
    for name in sorted(expected_files):
        if not name.endswith(".timer") or name not in installed:
            continue
        state = _observed_systemd_state(ctx, name, action="is-enabled", property_name="UnitFileState")
        if state not in {"enabled", "enabled-runtime", "disabled", "masked", "masked-runtime", "static", "indirect", "generated", "transient"}:
            state = "unknown"
        if state == "masked-runtime":
            state = "masked"
        states[name] = state
    return states


def _active_states(
    *,
    provider: str,
    expected_files: dict[str, dict[str, Any]],
    installed_units: list[str],
    ctx: dict[str, Any],
) -> dict[str, str]:
    if provider != "systemd" or not _live_systemctl_enabled(ctx):
        return {}
    installed = set(installed_units)
    states: dict[str, str] = {}
    for name in sorted(expected_files):
        if not name.endswith(".timer") or name not in installed:
            continue
        state = _observed_systemd_state(ctx, name, action="is-active", property_name="ActiveState")
        if state not in {
            "active",
            "reloading",
            "inactive",
            "failed",
            "activating",
            "deactivating",
            "maintenance",
            "refreshing",
        }:
            state = "unknown"
        states[name] = state
    return states


def _observed_systemd_state(ctx: dict[str, Any], name: str, *, action: str, property_name: str) -> str:
    properties = ctx.get("systemd_properties", {})
    if name in properties:
        return str(properties[name].get(property_name, "")).strip().lower()
    result = _run_systemctl(ctx, [action, name], run_cmd=ctx.get("run_cmd") or subprocess.run)
    stdout = str(result.get("stdout") or "").strip()
    output = (stdout or str(result.get("stderr") or "").strip()).lower().splitlines()
    return output[0].strip() if output else ""




def _profile_content_changed(profile: dict[str, Any], bundle: dict[str, Any]) -> bool:
    expected = _bundle_profile(bundle)
    keys = (
        "service_provider",
        "repo_root",
        "runtime_root",
        "accounts",
        "markets",
        "timeout_seconds",
        "config_paths",
        "services",
        "env_file",
        "deploy_user",
        "deploy_home",
        "auto_upgrade",
        "opend",
        "feishu_ws",
        "wechat_clawbot",
        "quality_monitoring",
        "secret_credentials",
        "restart",
    )
    return {key: profile.get(key) for key in keys if key in profile or key in expected} != {
        key: expected.get(key) for key in keys if key in profile or key in expected
    }


def _live_systemctl_enabled(ctx: dict[str, Any]) -> bool:
    """Use host systemctl only for the live unit root or an injected runner."""

    return bool(ctx.get("run_cmd_injected")) or Path(ctx["systemd_unit_root"]) == Path("/etc/systemd/system")


def _required_units(provider: str, expected_services: list[str]) -> list[str]:
    required = SYSTEMD_REQUIRED_MAINTENANCE_UNITS if provider == "systemd" else LAUNCHD_REQUIRED_MAINTENANCE_UNITS
    expected = set(expected_services)
    return sorted(unit for unit in required if unit in expected)


def _drift_summary(
    *,
    expected_services: list[str],
    missing_required_units: list[str],
    missing_profile_units: list[str],
    missing_installed_units: list[str],
    extra_profile_units: list[str],
    extra_installed_units: list[str],
    extra_managed_units: list[str],
    extra_managed_files: list[str],
    mismatched_units: list[str],
    missing_managed_files: list[str],
    mismatched_managed_files: list[str],
    mode_mismatched_managed_files: list[str],
    activation_drift_units: list[str],
    activation_unknown_units: list[str],
    preserved_activation_units: list[str],
    activation_preservation_conflicts: list[str],
    execution_drift_units: list[str],
    profile_content_changed: bool,
    compatibility_warning_count: int = 0,
) -> dict[str, Any]:
    warning_count = sum(
        1
        for values in (
            missing_profile_units,
            missing_installed_units,
            extra_profile_units,
            extra_installed_units,
            extra_managed_files,
            mismatched_units,
            missing_managed_files,
            mismatched_managed_files,
            mode_mismatched_managed_files,
            activation_drift_units,
            activation_unknown_units,
            execution_drift_units,
        )
        if values
    )
    if profile_content_changed:
        warning_count += 1
    warning_count += max(0, int(compatibility_warning_count))
    error_count = (
        int(bool(missing_required_units))
        + int(bool(missing_profile_units))
        + int(bool(missing_installed_units))
        + int(bool(extra_profile_units))
        + int(bool(extra_managed_units))
        + int(bool(mismatched_units))
        + int(bool(profile_content_changed))
        + int(bool(activation_drift_units))
        + int(bool(activation_unknown_units))
        + int(bool(activation_preservation_conflicts))
        + int(bool(missing_managed_files))
        + int(bool(mismatched_managed_files))
        + int(bool(mode_mismatched_managed_files))
        + int(bool(extra_managed_files))
        + int(bool(execution_drift_units))
    )
    status = "error" if error_count else ("warn" if warning_count else "ok")
    return {
        "ok": error_count == 0,
        "status": status,
        "error_count": error_count,
        "warning_count": warning_count,
        "expected_count": len(expected_services),
        "missing_required_units": missing_required_units,
        "missing_profile_count": len(missing_profile_units),
        "missing_installed_count": len(missing_installed_units),
        "extra_profile_count": len(extra_profile_units),
        "extra_installed_count": len(extra_installed_units),
        "extra_managed_file_count": len(extra_managed_files),
        "mismatched_count": len(mismatched_units),
        "managed_file_drift_count": (
            len(missing_managed_files)
            + len(mismatched_managed_files)
            + len(mode_mismatched_managed_files)
        ),
        "missing_managed_file_count": len(missing_managed_files),
        "mismatched_managed_file_count": len(mismatched_managed_files),
        "mode_mismatched_managed_file_count": len(mode_mismatched_managed_files),
        "activation_drift_count": len(activation_drift_units),
        "activation_unknown_count": len(activation_unknown_units),
        "preserved_activation_count": len(preserved_activation_units),
        "activation_preservation_conflict_count": len(
            activation_preservation_conflicts
        ),
        "execution_drift_count": len(execution_drift_units),
        "profile_content_changed": bool(profile_content_changed),
    }


def _summary_with_apply_errors(summary: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    out = dict(summary)
    out["ok"] = False
    out["status"] = "error"
    out["error_count"] = int(out.get("error_count") or 0) + len(errors)
    out["apply_error_count"] = len(errors)
    return out


def _manual_actions(
    *,
    provider: str,
    expected_files: dict[str, dict[str, Any]],
    missing_installed_units: list[str],
    mismatched_units: list[str],
    activation_drift_units: list[str],
    activation_unknown_units: list[str],
    activation_preservation_conflicts: list[str],
    execution_drift_units: list[str],
    extra_installed_units: list[str],
    extra_managed_files: list[str],
    missing_managed_files: list[str],
    mismatched_managed_files: list[str],
    mode_mismatched_managed_files: list[str],
    profile_path: Path,
) -> list[str]:
    actions: list[str] = []
    if (
        missing_installed_units
        or mismatched_units
        or activation_drift_units
        or activation_preservation_conflicts
        or execution_drift_units
        or extra_installed_units
        or extra_managed_files
        or missing_managed_files
        or mismatched_managed_files
        or mode_mismatched_managed_files
    ):
        actions.append(f"./om service drift --profile-path {profile_path} --confirm")
    if provider == "systemd":
        long_running = [
            name
            for name in missing_installed_units
            if name.endswith(".service")
            and ("trade-intake" in name or "feishu-ws" in name or "wechat-clawbot" in name)
            and "[Install]" in expected_files[name]["content"].splitlines()
        ]
        actions.extend(f"manual_enable_long_running_service: sudo systemctl enable --now {name}" for name in long_running)
        actions.extend(f"manual_review_unit_content: sudo systemctl cat {name}" for name in mismatched_units)
        actions.extend(
            f"manual_enable_timer: sudo systemctl enable --now {name}"
            for name in activation_drift_units
            if name.endswith(".timer")
        )
        actions.extend(
            f"manual_enable_service: sudo systemctl enable --now {name}"
            for name in activation_drift_units
            if not name.endswith(".timer")
        )
        actions.extend(
            "manual_check_activation_state: "
            f"systemctl is-enabled {name}; systemctl is-active {name}"
            for name in activation_unknown_units
        )
        actions.extend(
            "manual_review_preserved_activation_state: "
            f"systemctl is-enabled {name}; systemctl is-active {name}"
            for name in activation_preservation_conflicts
        )
        actions.extend(f"manual_restart_failed_oneshot: sudo systemctl start {name}" for name in execution_drift_units)
        actions.extend(f"manual_review_extra_unit: systemctl cat {name}" for name in extra_installed_units)
        actions.extend(
            f"manual_retire_managed_file: sudo rm -- {path}"
            for path in extra_managed_files
        )
    return actions


def _apply_service_drift(
    ctx: dict[str, Any],
    *,
    before: dict[str, Any],
    operations: list[dict[str, Any]],
    run_cmd: Callable[..., Any],
) -> dict[str, Any]:
    provider = str(ctx["provider"])
    if provider == "launchd":
        from src.application.service_lifecycle import reconcile_launchd_services
        result = reconcile_launchd_services(
            profile=ctx["profile"], repo_root=ctx["repo_root"], runtime_root=ctx["runtime_root"],
            run_cmd=run_cmd, confirm=True,
            preserved_activation_states=ctx.get("preserved_activation_states") or None,
        )
        operations.extend(result["operations"])
        if result["ok"]:
            ctx["profile"] = load_service_profile(ctx["profile_path"])
            ctx["profile_on_disk"] = dict(ctx["profile"])
        return result
    if provider != "systemd":
        return {
            "changed": False,
            "errors": [f"confirmed service drift apply is not implemented for provider: {provider}"],
            "written_units": [],
            "written_managed_files": [],
            "retired_managed_files": [],
            "enabled_timers": [],
            "enabled_services": [],
            "started_services": [],
            "restarted_timers": [],
            "retired_units": [],
            "profile_written": False,
        }
    bundle = _expected_bundle_from_profile(
        ctx.get("effective_profile") or ctx["profile"],
        provider=provider,
        repo_root=ctx["repo_root"],
        runtime_root=ctx["runtime_root"],
    )
    expected_files = _expected_install_files(bundle, provider=provider)
    expected_managed_files = _expected_managed_files(bundle, provider=provider)
    missing = set(before.get("missing_installed_units") or [])
    mismatched = set(before.get("mismatched_units") or [])
    units_to_write = missing | mismatched
    missing_managed = set(before.get("missing_managed_files") or [])
    mismatched_managed = set(before.get("mismatched_managed_files") or [])
    mode_mismatched_managed = set(before.get("mode_mismatched_managed_files") or [])
    managed_files_to_write = (
        missing_managed | mismatched_managed | mode_mismatched_managed
    )
    extra_managed = set(before.get("extra_managed_files") or [])
    written_units: list[str] = []
    written_managed_files: list[str] = []
    retired_managed_files: list[str] = []
    errors: list[str] = []
    for name in sorted(units_to_write):
        item = expected_files.get(name)
        if not item:
            continue
        path = _install_path(item, provider=provider, ctx=ctx)
        write_result = _write_text_with_sudo_fallback(
            path,
            str(item.get("content") or ""),
            ctx=ctx,
            run_cmd=run_cmd,
        )
        operations.append({**write_result, "unit": name})
        if not write_result.get("ok"):
            errors.append(f"write {path}: {write_result.get('error') or write_result.get('stderr') or write_result.get('returncode')}")
            continue
        written_units.append(name)

    for key in sorted(managed_files_to_write):
        item = expected_managed_files.get(key)
        if not item:
            continue
        path = _install_path(item, provider=provider, ctx=ctx)
        write_result = _write_text_with_sudo_fallback(
            path,
            str(item.get("content") or ""),
            ctx=ctx,
            run_cmd=run_cmd,
            mode=(int(item["mode"]) if item.get("mode") is not None else None),
            owner_uid=(
                int(ctx.get("managed_root_uid", 0))
                if item.get("owner_uid") == 0
                else (int(item["owner_uid"]) if item.get("owner_uid") is not None else None)
            ),
            owner_gid=(
                int(ctx.get("managed_root_gid", 0))
                if item.get("owner_gid") == 0
                else (int(item["owner_gid"]) if item.get("owner_gid") is not None else None)
            ),
        )
        operations.append({**write_result, "managed_file": key})
        if not write_result.get("ok"):
            errors.append(
                f"write {path}: "
                f"{write_result.get('error') or write_result.get('stderr') or write_result.get('returncode')}"
            )
            continue
        written_managed_files.append(key)

    for key in sorted(extra_managed):
        path = _managed_path_from_key(key, ctx=ctx)
        delete_result = _delete_unit_with_sudo_fallback(path, run_cmd=run_cmd)
        operations.append({**delete_result, "managed_file": key})
        if not delete_result.get("ok"):
            errors.append(
                f"delete {path}: "
                f"{delete_result.get('error') or delete_result.get('stderr') or delete_result.get('returncode')}"
            )
            continue
        retired_managed_files.append(key)

    profile_written = False
    if before.get("profile_content_changed"):
        try:
            ctx["profile_path"].parent.mkdir(parents=True, exist_ok=True)
            ctx["profile_path"].write_text(_expected_profile_content(bundle), encoding="utf-8")
        except Exception as exc:
            errors.append(f"write {ctx['profile_path']}: {type(exc).__name__}: {exc}")
        else:
            profile_written = True
            ctx["profile"] = _bundle_profile(bundle)
            ctx["profile_on_disk"] = dict(ctx["profile"])
            operations.append({"operation": "write_profile", "path": str(ctx["profile_path"]), "ok": True})

    enabled_timers: list[str] = []
    enabled_services: list[str] = []
    started_services: list[str] = []
    restarted_timers: list[str] = []
    deferred_restart_units: list[str] = []
    retired_units: list[str] = []
    activation_drift = set(before.get("activation_drift_units") or [])
    preserved_activation = set(
        before.get("preserved_activation_units") or []
    )
    live_systemctl = _live_systemctl_enabled(ctx)
    systemd_definition_changed = bool(
        written_units
        or any(
            expected_managed_files.get(key, {}).get("kind")
            in SYSTEMD_MANAGED_DROPIN_KINDS
            for key in written_managed_files
        )
        or bool(retired_managed_files)
    )
    if systemd_definition_changed and live_systemctl:
        result = _run_systemctl(ctx, ["daemon-reload"], run_cmd=run_cmd)
        operations.append(result)
        if not result.get("ok"):
            errors.append(f"daemon-reload: {result.get('stderr') or result.get('stdout') or result.get('error') or result.get('returncode')}")
    for name in sorted(
        item
        for item in activation_drift
        if live_systemctl and before.get("activation_states", {}).get(item) == "masked"
    ):
        result = _run_systemctl(ctx, ["unmask", name], run_cmd=run_cmd)
        operations.append(result)
        if not result.get("ok"):
            errors.append(f"unmask {name}: {result.get('stderr') or result.get('stdout') or result.get('returncode')}")
    for name in sorted(
        item
        for item in missing | activation_drift
        if item not in preserved_activation
        and live_systemctl
        and item.endswith(".timer")
    ):
        result = _run_systemctl(ctx, ["enable", "--now", name], run_cmd=run_cmd)
        operations.append(result)
        if result.get("ok"):
            enabled_timers.append(name)
        else:
            errors.append(f"enable {name}: {result.get('stderr') or result.get('stdout') or result.get('returncode')}")
    for name in sorted(
        item
        for item in mismatched
        if live_systemctl
        and item.endswith(".timer")
        and item in written_units
        and item not in preserved_activation
    ):
        result = _run_systemctl(ctx, ["restart", name], run_cmd=run_cmd)
        operations.append(result)
        if result.get("ok"):
            restarted_timers.append(name)
        else:
            errors.append(f"restart {name}: {result.get('stderr') or result.get('stdout') or result.get('returncode')}")
    deferred_restart_units = sorted(
        preserved_activation & mismatched & set(written_units)
    )
    retired_paths_changed = False
    for name in before.get("extra_managed_units", []):
        if live_systemctl:
            stop_result = _run_systemctl(ctx, ["disable", "--now", name], run_cmd=run_cmd)
            operations.append(stop_result)
            if not stop_result.get("ok"):
                errors.append(
                    f"retire {name}: "
                    f"{stop_result.get('stderr') or stop_result.get('stdout') or stop_result.get('returncode')}"
                )
                continue
        path = Path(ctx["systemd_unit_root"]) / name
        delete_result = _delete_unit_with_sudo_fallback(path, run_cmd=run_cmd)
        operations.append({**delete_result, "unit": name})
        if not delete_result.get("ok"):
            errors.append(f"delete {path}: {delete_result.get('error') or delete_result.get('stderr') or delete_result.get('returncode')}")
            continue
        retired_units.append(name)
        retired_paths_changed = True
    if retired_paths_changed and live_systemctl:
        result = _run_systemctl(ctx, ["daemon-reload"], run_cmd=run_cmd)
        operations.append(result)
        if not result.get("ok"):
            errors.append(f"daemon-reload after retire: {result.get('stderr') or result.get('stdout') or result.get('returncode')}")

    return {
        "changed": bool(
            written_units
            or written_managed_files
            or retired_managed_files
            or profile_written
            or enabled_timers
            or enabled_services
            or started_services
            or restarted_timers
            or retired_units
        ),
        "errors": errors,
        "written_units": written_units,
        "written_managed_files": written_managed_files,
        "retired_managed_files": retired_managed_files,
        "enabled_timers": enabled_timers,
        "enabled_services": enabled_services,
        "started_services": started_services,
        "restarted_timers": restarted_timers,
        "preserved_activation_units": sorted(preserved_activation),
        "deferred_restart_units": deferred_restart_units,
        "retired_units": retired_units,
        "profile_written": profile_written,
    }


def _delete_unit_with_sudo_fallback(path: Path, *, run_cmd: Callable[..., Any]) -> dict[str, Any]:
    try:
        path.unlink()
        return {"operation": "delete_unit", "path": str(path), "ok": True, "sudo_fallback": False}
    except FileNotFoundError:
        return {"operation": "delete_unit", "path": str(path), "ok": True, "sudo_fallback": False, "already_missing": True}
    except Exception as exc:
        first_error = f"{type(exc).__name__}: {exc}"
    command = ["sudo", "-n", "rm", "--", str(path)]
    try:
        proc = run_cmd(command, capture_output=True, text=True, timeout=60, check=False)
    except Exception as exc:
        return {
            "operation": "delete_unit",
            "path": str(path),
            "ok": False,
            "error": f"{first_error}; sudo fallback failed: {type(exc).__name__}: {exc}",
            "sudo_fallback": True,
            "command": command,
        }
    rc = int(getattr(proc, "returncode", 1))
    return {
        "operation": "delete_unit",
        "path": str(path),
        "ok": rc == 0,
        "error": None if rc == 0 else first_error,
        "sudo_fallback": True,
        "command": command,
        "returncode": rc,
        "stdout": str(getattr(proc, "stdout", "") or "")[-2000:],
        "stderr": str(getattr(proc, "stderr", "") or "")[-2000:],
    }


def _run_systemctl(ctx: dict[str, Any], args: list[str], *, run_cmd: Callable[..., Any]) -> dict[str, Any]:
    read_only = bool(args) and args[0] in {"is-active", "is-enabled", "show"}
    prefix = ["systemctl"] if read_only else _systemctl_prefix(ctx["profile"])
    command = [*prefix, *args]
    try:
        proc = run_cmd(command, capture_output=True, text=True, timeout=60, check=False)
    except Exception as exc:
        return {
            "operation": "systemctl",
            "command": command,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    stdout = str(getattr(proc, "stdout", "") or "")
    stderr = str(getattr(proc, "stderr", "") or "")
    rc = int(getattr(proc, "returncode", 1))
    result = {
        "operation": "systemctl",
        "command": command,
        "ok": rc == 0,
        "returncode": rc,
        "stdout": stdout[-2000:],
        "stderr": stderr[-2000:],
    }
    if read_only or result["ok"] or not command or command[0] == "sudo":
        return result
    if not _looks_like_systemctl_permission_error(stdout=stdout, stderr=stderr):
        return result
    retry_command = ["sudo", "-n", *command]
    try:
        proc = run_cmd(retry_command, capture_output=True, text=True, timeout=60, check=False)
    except Exception as exc:
        return {
            **result,
            "ok": False,
            "sudo_fallback": True,
            "sudo_command": retry_command,
            "sudo_error": f"{type(exc).__name__}: {exc}",
        }
    retry_stdout = str(getattr(proc, "stdout", "") or "")
    retry_stderr = str(getattr(proc, "stderr", "") or "")
    retry_rc = int(getattr(proc, "returncode", 1))
    return {
        "operation": "systemctl",
        "command": retry_command,
        "initial_command": command,
        "sudo_fallback": True,
        "ok": retry_rc == 0,
        "returncode": retry_rc,
        "stdout": retry_stdout[-2000:],
        "stderr": retry_stderr[-2000:],
    }


def _write_text_with_sudo_fallback(
    path: Path,
    content: str,
    *,
    ctx: dict[str, Any],
    run_cmd: Callable[..., Any],
    mode: int | None = None,
    owner_uid: int | None = None,
    owner_gid: int | None = None,
) -> dict[str, Any]:
    if (owner_uid is None) != (owner_gid is None):
        return {
            "operation": "write_unit",
            "path": str(path),
            "ok": False,
            "error": "owner_uid and owner_gid must be configured together",
            "sudo_fallback": False,
        }
    if owner_uid is not None and path.is_symlink():
        return {
            "operation": "write_unit",
            "path": str(path),
            "ok": False,
            "error": "managed privileged path must not be a symbolic link",
            "sudo_fallback": False,
        }
    direct_owner_allowed = owner_uid is None or os.geteuid() == owner_uid
    if direct_owner_allowed:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            if owner_uid is not None and owner_gid is not None:
                os.chown(path, owner_uid, owner_gid)
            if mode is not None:
                path.chmod(mode)
            return {
                "operation": "write_unit",
                "path": str(path),
                "ok": True,
                "sudo_fallback": False,
            }
        except Exception as exc:
            first_error = f"{type(exc).__name__}: {exc}"
    else:
        first_error = "privileged ownership requires sudo installation"

    if str(ctx.get("provider") or "") != "systemd":
        return {"operation": "write_unit", "path": str(path), "ok": False, "error": first_error, "sudo_fallback": False}

    mkdir_command = ["sudo", "-n", "install", "-d"]
    if owner_uid is not None and owner_gid is not None:
        mkdir_command.extend(
            ["-o", str(owner_uid), "-g", str(owner_gid), "-m", "0755"]
        )
    mkdir_command.append(str(path.parent))
    if owner_uid is not None and owner_gid is not None:
        write_command = [
            "sudo",
            "-n",
            "install",
            "-o",
            str(owner_uid),
            "-g",
            str(owner_gid),
            "-m",
            f"{int(mode if mode is not None else 0o644):04o}",
            "/dev/stdin",
            str(path),
        ]
    else:
        write_command = ["sudo", "-n", "sh", "-c", 'cat > "$1"', "sh", str(path)]
    try:
        mkdir_proc = run_cmd(mkdir_command, capture_output=True, text=True, timeout=60, check=False)
        mkdir_rc = int(getattr(mkdir_proc, "returncode", 1))
        if mkdir_rc != 0:
            return {
                "operation": "write_unit",
                "path": str(path),
                "ok": False,
                "error": first_error,
                "sudo_fallback": True,
                "sudo_command": mkdir_command,
                "returncode": mkdir_rc,
                "stdout": str(getattr(mkdir_proc, "stdout", "") or "")[-2000:],
                "stderr": str(getattr(mkdir_proc, "stderr", "") or "")[-2000:],
            }
        write_proc = run_cmd(write_command, input=content, capture_output=True, text=True, timeout=60, check=False)
        write_rc = int(getattr(write_proc, "returncode", 1))
        chmod_proc = None
        chmod_command = None
        if write_rc == 0 and mode is not None and owner_uid is None:
            chmod_command = ["sudo", "-n", "chmod", f"{mode:04o}", str(path)]
            chmod_proc = run_cmd(
                chmod_command,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
    except Exception as exc:
        return {
            "operation": "write_unit",
            "path": str(path),
            "ok": False,
            "error": f"{first_error}; sudo fallback failed: {type(exc).__name__}: {exc}",
            "sudo_fallback": True,
            "sudo_command": write_command,
        }
    chmod_rc = int(getattr(chmod_proc, "returncode", 0)) if chmod_proc is not None else 0
    ownership_ok = True
    if write_rc == 0 and owner_uid is not None and owner_gid is not None:
        if not path.exists() or path.is_symlink():
            ownership_ok = False
        else:
            try:
                metadata = path.stat()
            except OSError:
                ownership_ok = False
            else:
                ownership_ok = (
                    metadata.st_uid == owner_uid
                    and metadata.st_gid == owner_gid
                    and (mode is None or (metadata.st_mode & 0o777) == mode)
                )
    ok = write_rc == 0 and chmod_rc == 0 and ownership_ok
    if ok:
        error = None
    elif write_rc != 0:
        error = first_error
    elif chmod_rc != 0:
        error = f"chmod failed: {path}"
    else:
        error = f"ownership verification failed: {path}"
    result_rc = (
        write_rc
        if write_rc != 0
        else (chmod_rc if chmod_rc != 0 else (0 if ownership_ok else 1))
    )
    return {
        "operation": "write_unit",
        "path": str(path),
        "ok": ok,
        "error": error,
        "sudo_fallback": True,
        "sudo_command": chmod_command or write_command,
        "returncode": result_rc,
        "stdout": str(
            getattr(chmod_proc if chmod_proc is not None else write_proc, "stdout", "")
            or ""
        )[-2000:],
        "stderr": str(
            getattr(chmod_proc if chmod_proc is not None else write_proc, "stderr", "")
            or ""
        )[-2000:],
    }


def _looks_like_systemctl_permission_error(*, stdout: str, stderr: str) -> bool:
    text = f"{stdout}\n{stderr}".lower()
    return any(marker in text for marker in ("access denied", "permission denied", "interactive authentication required"))


def _systemctl_prefix(profile: dict[str, Any]) -> list[str]:
    restart = profile.get("restart")
    restart_profile = restart if isinstance(restart, dict) else {}
    prefix = restart_profile.get("command_prefix")
    if isinstance(prefix, list) and prefix:
        parts = [str(item).strip() for item in prefix if str(item).strip()]
        if parts:
            return parts
    deploy_user = str(profile.get("deploy_user") or "").strip()
    if deploy_user and deploy_user != "root":
        return ["sudo", "-n", "systemctl"]
    return ["systemctl"]


__all__ = [
    "service_drift",
    "service_drift_status",
]
