from __future__ import annotations

import copy
import json
import os
import shutil
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from src.application.service_deploy import (
    GROUP_QUERY_REVIEW,
    has_group_query_deployment,
    is_group_query_unit,
    _systemd_properties,
    DEFAULT_FEISHU_AGENT_CREDENTIAL_ENV_FILE,
    DEFAULT_FEISHU_AGENT_CREDENTIAL_HELPER,
    DEFAULT_FEISHU_AGENT_CREDENTIAL_STORE,
    DEFAULT_FEISHU_HOLDINGS_CREDENTIAL_STORE,
    DEFAULT_SECRET_CREDENTIAL_HELPER,
    DEFAULT_SECRET_CREDENTIAL_DELIVERY,
    DEFAULT_SECRET_CREDENTIAL_STORE_ROOT,
    FEISHU_AGENT_CREDENTIAL_DROPIN,
    FEISHU_AGENT_CREDENTIAL_SERVICE,
    SECRET_CREDENTIAL_DROPIN,
    load_service_profile,
    render_service_bundle_from_profile as _expected_bundle_from_profile,
    _bundle_profile,
    _service_names_from_profile,
    managed_systemd_unit_names,
    normalize_secret_credential_delivery,
    render_service_bundle,
)
from src.application.secret_store import credential_spec
from domain.storage.json_io import atomic_write_private_json


SYSTEMD_REQUIRED_MAINTENANCE_UNITS = (
    FEISHU_AGENT_CREDENTIAL_SERVICE,
    "options-monitor-projection-verify.timer",
)
LAUNCHD_REQUIRED_MAINTENANCE_UNITS = (
    "com.options-monitor.projection-verify",)
LEGACY_FEISHU_AGENT_CREDENTIAL_UNIT_PATH = Path(
    "/usr/lib/systemd/system/options-monitor-feishu-agent-credential.service"
)
SYSTEMD_MANAGED_DROPIN_KINDS = frozenset(
    {"systemd_dropin", "systemd_secret_dropin"}
)
SECRET_BACKEND_COMPAT_DROPIN = "zzzzz-secret-backend-compat.conf"
AUTO_UPGRADE_SYSTEMD_TIMER = "options-monitor-upgrade.timer"
AUTO_UPGRADE_SYSTEMD_SERVICE = "options-monitor-upgrade.service"
AUTO_UPGRADE_SYSTEMD_UNITS = (
    AUTO_UPGRADE_SYSTEMD_TIMER,
    AUTO_UPGRADE_SYSTEMD_SERVICE,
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


def migrate_service_credentials(
    *,
    repo_root: str | Path | None = None,
    runtime_root: str | Path | None = None,
    profile_path: str | Path | None = None,
    secret_credential_delivery: str,
    secret_credential_store_root: str | Path | None = None,
    confirm: bool = False,
    systemd_unit_root: str | Path | None = None,
    managed_root_uid: int = 0,
    managed_root_gid: int = 0,
    run_cmd: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Migrate the deprecated shared secret env materializer to per-unit credentials.

    The command is dry-run by default. Confirmed execution validates every required
    encrypted credential without emitting plaintext, reconciles the target profile,
    restarts only active long-running credential consumers, and retires the legacy
    tmpfs env file after the new path has started successfully. A failed transition
    attempts to restore the original profile and restart the previously active set.
    """

    delivery = normalize_secret_credential_delivery(secret_credential_delivery)
    command_runner = run_cmd or subprocess.run
    initial = _load_profile_and_paths(
        repo_root=repo_root,
        runtime_root=runtime_root,
        profile_path=profile_path,
        profile=None,
        systemd_unit_root=systemd_unit_root,
        managed_root_uid=managed_root_uid,
        managed_root_gid=managed_root_gid,
    )
    initial["run_cmd"] = command_runner
    initial["run_cmd_injected"] = run_cmd is not None
    original_profile = copy.deepcopy(initial["profile"])
    if any(has_group_query_deployment(initial.get(key) or {}) for key in ("profile", "profile_on_disk")):
        return _credential_migration_result(
            initial, delivery=delivery, confirm=confirm, ok=False, supported=False,
            status=GROUP_QUERY_REVIEW, reason=GROUP_QUERY_REVIEW,
        )
    provider = str(initial.get("provider") or "").strip().lower()
    if provider != "systemd":
        return _credential_migration_result(
            initial,
            delivery=delivery,
            confirm=confirm,
            ok=False,
            supported=False,
            status="blocked",
            reason=(
                "service_profile_missing"
                if not provider
                else "credential_migration_requires_systemd"
            ),
        )

    rollback_profile, _compatibility_warnings = (
        _effective_profile_with_legacy_feishu_credential(
            original_profile,
            ctx=initial,
        )
    )
    rollback_profile = copy.deepcopy(rollback_profile)
    target_profile = _secret_credential_migration_profile(
        rollback_profile,
        delivery=delivery,
        store_root=secret_credential_store_root,
    )
    original_drift = service_drift(
        repo_root=initial["repo_root"],
        runtime_root=initial["runtime_root"],
        profile_path=initial["profile_path"],
        profile=original_profile,
        confirm=False,
        systemd_unit_root=initial["systemd_unit_root"],
        managed_root_uid=managed_root_uid,
        managed_root_gid=managed_root_gid,
        run_cmd=command_runner,
    )
    unrelated_drift = _unrelated_secret_migration_drift(original_drift)
    if unrelated_drift:
        return _credential_migration_result(
            initial,
            delivery=delivery,
            confirm=confirm,
            ok=False,
            supported=True,
            status="blocked",
            reason="unrelated_service_drift_must_be_reconciled_first",
            precondition_drift=original_drift,
            unrelated_drift=unrelated_drift,
            remediation=[
                "reconcile ordinary service drift before changing credential delivery",
            ],
        )

    target_bundle = _expected_bundle_from_profile(
        target_profile,
        provider=provider,
        repo_root=initial["repo_root"],
        runtime_root=initial["runtime_root"],
    )
    expected_profile = _bundle_profile(target_bundle)
    credential_ids = _profile_systemd_credential_ids(expected_profile)
    if not credential_ids:
        return _credential_migration_result(
            initial,
            delivery=delivery,
            confirm=confirm,
            ok=False,
            supported=True,
            status="blocked",
            reason="no_registered_credential_consumers",
            precondition_drift=original_drift,
        )

    target_drift = service_drift(
        repo_root=initial["repo_root"],
        runtime_root=initial["runtime_root"],
        profile_path=initial["profile_path"],
        profile=target_profile,
        confirm=False,
        systemd_unit_root=initial["systemd_unit_root"],
        managed_root_uid=managed_root_uid,
        managed_root_gid=managed_root_gid,
        run_cmd=command_runner,
    )
    restart_consumers = _credential_restart_consumers(expected_profile)
    active_probe = _active_credential_consumers(
        initial,
        profile=expected_profile,
        service_names=restart_consumers,
        run_cmd=command_runner,
    )
    legacy_paths = _legacy_secret_runtime_paths(rollback_profile)
    legacy_detected = _legacy_secret_delivery_detected(
        rollback_profile,
        original_drift=original_drift,
        legacy_paths=legacy_paths,
    )
    current_secret_raw = rollback_profile.get("secret_credentials")
    current_secret = current_secret_raw if isinstance(current_secret_raw, dict) else {}
    current_delivery = (
        normalize_secret_credential_delivery(current_secret.get("delivery"))
        if current_secret.get("enabled")
        else None
    )
    if current_delivery is not None and current_delivery != delivery:
        return _credential_migration_result(
            initial,
            delivery=delivery,
            confirm=confirm,
            ok=False,
            supported=True,
            status="blocked",
            reason="existing_secure_delivery_transition_not_supported",
            precondition_drift=original_drift,
            target_drift=target_drift,
            current_secret_credential_delivery=current_delivery,
            remediation=[
                "use a dedicated credential-delivery transition that verifies and retires the previous per-unit runtime",
            ],
        )
    already_migrated = bool(
        not legacy_detected
        and current_secret.get("enabled")
        and str(current_secret.get("delivery") or "").strip().lower() == delivery
        and target_drift.get("summary", {}).get("ok")
    )
    base = _credential_migration_result(
        initial,
        delivery=delivery,
        confirm=confirm,
        ok=True,
        supported=True,
        status="already_migrated" if already_migrated else "dry_run",
        reason=None,
        precondition_drift=original_drift,
        target_drift=target_drift,
        credential_ids=credential_ids,
        restart_consumers=restart_consumers,
        active_consumer_probe=active_probe,
        legacy_paths=[str(path) for path in legacy_paths],
        oneshot_consumers=_credential_oneshot_consumers(expected_profile),
    )
    if already_migrated or not confirm:
        return base
    if not active_probe.get("supported"):
        return {
            **base,
            "ok": False,
            "status": "blocked",
            "reason": "active_consumer_probe_unavailable",
        }
    if active_probe.get("errors"):
        return {
            **base,
            "ok": False,
            "status": "blocked",
            "reason": "active_consumer_probe_failed",
        }

    preflight = _preflight_encrypted_credentials(
        delivery=delivery,
        store_root=Path(str(expected_profile["secret_credentials"]["store_root"])),
        credential_ids=credential_ids,
        run_cmd=command_runner,
    )
    if not preflight.get("ok"):
        return {
            **base,
            "ok": False,
            "status": "blocked",
            "reason": "encrypted_credential_preflight_failed",
            "preflight": preflight,
        }

    try:
        backup_path = _backup_service_profile(initial["profile_path"])
    except Exception as exc:
        return {
            **base,
            "ok": False,
            "status": "blocked",
            "reason": "service_profile_backup_failed",
            "error": f"{type(exc).__name__}: {exc}",
            "preflight": preflight,
        }

    active_services = list(active_probe.get("active") or [])
    target_helper_path = _runtime_credential_helper_path(expected_profile)
    target_helper_existed = bool(
        target_helper_path is not None
        and (target_helper_path.exists() or target_helper_path.is_symlink())
    )
    reconcile = service_drift(
        repo_root=initial["repo_root"],
        runtime_root=initial["runtime_root"],
        profile_path=initial["profile_path"],
        profile=target_profile,
        confirm=True,
        systemd_unit_root=initial["systemd_unit_root"],
        managed_root_uid=managed_root_uid,
        managed_root_gid=managed_root_gid,
        run_cmd=command_runner,
    )
    if _service_drift_apply_failed(reconcile):
        rollback = _rollback_secret_credential_migration(
            initial,
            original_profile=rollback_profile,
            target_profile=expected_profile,
            target_helper_existed=target_helper_existed,
            active_services=active_services,
            managed_root_uid=managed_root_uid,
            managed_root_gid=managed_root_gid,
            run_cmd=command_runner,
        )
        return {
            **base,
            "ok": False,
            "status": "rolled_back" if rollback.get("ok") else "rollback_failed",
            "changed": bool(reconcile.get("changed")),
            "reason": "target_service_reconcile_failed",
            "backup_path": str(backup_path),
            "preflight": preflight,
            "service_reconcile": reconcile,
            "rollback": rollback,
        }

    restart = _restart_and_verify_credential_consumers(
        initial,
        profile=expected_profile,
        service_names=active_services,
        run_cmd=command_runner,
    )
    if not restart.get("ok"):
        rollback = _rollback_secret_credential_migration(
            initial,
            original_profile=rollback_profile,
            target_profile=expected_profile,
            target_helper_existed=target_helper_existed,
            active_services=active_services,
            managed_root_uid=managed_root_uid,
            managed_root_gid=managed_root_gid,
            run_cmd=command_runner,
        )
        return {
            **base,
            "ok": False,
            "status": "rolled_back" if rollback.get("ok") else "rollback_failed",
            "changed": True,
            "reason": "credential_consumer_restart_failed",
            "backup_path": str(backup_path),
            "preflight": preflight,
            "service_reconcile": reconcile,
            "restart": restart,
            "rollback": rollback,
        }

    post_restart_drift = service_drift(
        repo_root=initial["repo_root"],
        runtime_root=initial["runtime_root"],
        profile_path=initial["profile_path"],
        confirm=False,
        systemd_unit_root=initial["systemd_unit_root"],
        managed_root_uid=managed_root_uid,
        managed_root_gid=managed_root_gid,
        run_cmd=command_runner,
    )
    if not post_restart_drift.get("summary", {}).get("ok"):
        rollback = _rollback_secret_credential_migration(
            initial,
            original_profile=rollback_profile,
            target_profile=expected_profile,
            target_helper_existed=target_helper_existed,
            active_services=active_services,
            managed_root_uid=managed_root_uid,
            managed_root_gid=managed_root_gid,
            run_cmd=command_runner,
        )
        return {
            **base,
            "ok": False,
            "status": "rolled_back" if rollback.get("ok") else "rollback_failed",
            "changed": True,
            "reason": "post_restart_target_drift_failed",
            "backup_path": str(backup_path),
            "preflight": preflight,
            "service_reconcile": reconcile,
            "restart": restart,
            "post_restart_drift": post_restart_drift,
            "rollback": rollback,
        }

    cleanup = _retire_legacy_secret_runtime_paths(
        initial,
        paths=legacy_paths,
        run_cmd=command_runner,
    )
    final_drift = service_drift(
        repo_root=initial["repo_root"],
        runtime_root=initial["runtime_root"],
        profile_path=initial["profile_path"],
        confirm=False,
        systemd_unit_root=initial["systemd_unit_root"],
        managed_root_uid=managed_root_uid,
        managed_root_gid=managed_root_gid,
        run_cmd=command_runner,
    )
    complete = bool(cleanup.get("ok") and final_drift.get("summary", {}).get("ok"))
    return {
        **base,
        "ok": complete,
        "status": "migrated" if complete else "migration_incomplete",
        "changed": True,
        "reason": None if complete else "post_migration_cleanup_or_drift_failed",
        "backup_path": str(backup_path),
        "preflight": preflight,
        "service_reconcile": reconcile,
        "restart": restart,
        "post_restart_drift": post_restart_drift,
        "legacy_cleanup": cleanup,
        "final_drift": final_drift,
    }


def _credential_migration_result(
    ctx: dict[str, Any],
    *,
    delivery: str,
    confirm: bool,
    ok: bool,
    supported: bool,
    status: str,
    reason: str | None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "checked": True,
        "supported": supported,
        "ok": ok,
        "status": status,
        "reason": reason,
        "confirmed": bool(confirm),
        "changed": False,
        "secret_credential_delivery": delivery,
        "profile_path": str(ctx["profile_path"]),
        "repo_root": str(ctx["repo_root"]),
        "runtime_root": str(ctx["runtime_root"]),
        "values_exposed": False,
        **extra,
    }


def _secret_credential_migration_profile(
    profile: dict[str, Any],
    *,
    delivery: str,
    store_root: str | Path | None,
) -> dict[str, Any]:
    target = copy.deepcopy(profile)
    services = target.get("services")
    if isinstance(services, list):
        target["services"] = [
            item
            for item in services
            if str(item.get("name") if isinstance(item, dict) else item or "").strip()
            != FEISHU_AGENT_CREDENTIAL_SERVICE
        ]
    target["feishu_agent_credential"] = {"enabled": False}
    current_raw = target.get("secret_credentials")
    current = current_raw if isinstance(current_raw, dict) else {}
    selected_store = Path(
        str(
            store_root
            or current.get("store_root")
            or DEFAULT_SECRET_CREDENTIAL_STORE_ROOT
        )
    ).expanduser()
    if not selected_store.is_absolute() or ".." in selected_store.parts:
        raise ValueError("secret credential store root must be an absolute normalized path")
    target["secret_credentials"] = {
        "enabled": True,
        "backend": "systemd",
        "delivery": delivery,
        "store_root": str(selected_store),
        "legacy_env_materializer_enabled": False,
    }
    return target


def _profile_systemd_credential_ids(profile: dict[str, Any]) -> list[str]:
    secret_raw = profile.get("secret_credentials")
    secret = secret_raw if isinstance(secret_raw, dict) else {}
    bindings_raw = secret.get("service_credentials")
    bindings = bindings_raw if isinstance(bindings_raw, dict) else {}
    credential_ids: set[str] = set()
    for raw_names in bindings.values():
        names = raw_names if isinstance(raw_names, list) else []
        for logical_name in names:
            spec = credential_spec(str(logical_name or ""))
            if spec is None:
                raise ValueError("rendered service profile contains an unknown credential")
            credential_ids.add(spec.systemd_credential_id)
    return sorted(credential_ids)


def _credential_restart_consumers(profile: dict[str, Any]) -> list[str]:
    secret_raw = profile.get("secret_credentials")
    secret = secret_raw if isinstance(secret_raw, dict) else {}
    bindings_raw = secret.get("service_credentials")
    bindings = bindings_raw if isinstance(bindings_raw, dict) else {}
    restart_raw = profile.get("restart")
    restart = restart_raw if isinstance(restart_raw, dict) else {}
    restart_names_raw = restart.get("services")
    restart_names = restart_names_raw if isinstance(restart_names_raw, list) else []
    return sorted(
        {
            str(name)
            for name in restart_names
            if str(name) in bindings and str(name).endswith(".service")
        }
    )


def _credential_oneshot_consumers(profile: dict[str, Any]) -> list[str]:
    secret_raw = profile.get("secret_credentials")
    secret = secret_raw if isinstance(secret_raw, dict) else {}
    bindings_raw = secret.get("service_credentials")
    bindings = bindings_raw if isinstance(bindings_raw, dict) else {}
    restartable = set(_credential_restart_consumers(profile))
    return sorted(
        name
        for name in bindings
        if str(name).endswith(".service") and name not in restartable
    )


def _credential_managed_path(path: str) -> bool:
    name = Path(path).name
    return name in {
        FEISHU_AGENT_CREDENTIAL_DROPIN,
        SECRET_CREDENTIAL_DROPIN,
        SECRET_BACKEND_COMPAT_DROPIN,
        DEFAULT_FEISHU_AGENT_CREDENTIAL_HELPER.name,
        DEFAULT_SECRET_CREDENTIAL_HELPER.name,
    }


def _unrelated_secret_migration_drift(drift: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for key in (
        "missing_profile_units",
        "missing_installed_units",
        "extra_profile_units",
        "extra_installed_units",
        "mismatched_units",
        "activation_drift_units",
        "activation_unknown_units",
        "execution_drift_units",
    ):
        values = [
            str(item)
            for item in drift.get(key) or []
            if str(item) != FEISHU_AGENT_CREDENTIAL_SERVICE
        ]
        if values:
            out[key] = values
    for key in (
        "missing_managed_files",
        "extra_managed_files",
        "mismatched_managed_files",
        "mode_mismatched_managed_files",
    ):
        values = [
            str(item)
            for item in drift.get(key) or []
            if not _credential_managed_path(str(item))
        ]
        if values:
            out[key] = values
    return out


def _active_credential_consumers(
    ctx: dict[str, Any],
    *,
    profile: dict[str, Any],
    service_names: list[str],
    run_cmd: Callable[..., Any],
) -> dict[str, Any]:
    probe_ctx = {**ctx, "profile": profile, "run_cmd": run_cmd, "run_cmd_injected": ctx.get("run_cmd_injected", False)}
    if not _live_systemctl_enabled(probe_ctx):
        return {"supported": False, "active": [], "inactive": [], "states": {}, "errors": []}
    active: list[str] = []
    inactive: list[str] = []
    states: dict[str, str] = {}
    errors: list[str] = []
    for name in service_names:
        result = _run_systemctl(probe_ctx, ["is-active", name], run_cmd=run_cmd)
        text = str(result.get("stdout") or result.get("stderr") or "").strip().lower()
        state = text.splitlines()[0].strip() if text else "unknown"
        states[name] = state
        if state in {"active", "reloading"}:
            active.append(name)
        elif state in {"inactive", "deactivating"}:
            inactive.append(name)
        else:
            errors.append(name)
    return {
        "supported": True,
        "active": active,
        "inactive": inactive,
        "states": states,
        "errors": errors,
    }


def _preflight_encrypted_credentials(
    *,
    delivery: str,
    store_root: Path,
    credential_ids: list[str],
    run_cmd: Callable[..., Any],
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    if delivery == "runtime-files":
        command = [
            "/usr/bin/findmnt",
            "--noheadings",
            "--output",
            "FSTYPE",
            "--target",
            "/run",
        ]
        try:
            proc = run_cmd(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=10,
                check=False,
            )
            fstype = str(getattr(proc, "stdout", "") or "").strip()
            ok = int(getattr(proc, "returncode", 1)) == 0 and fstype == "tmpfs"
        except Exception:
            ok = False
        checks.append({"check": "runtime_tmpfs", "ok": ok})
        if not ok:
            return {"ok": False, "checks": checks, "values_exposed": False}

    try:
        is_root = os.geteuid() == 0
    except (AttributeError, OSError):
        is_root = False
    prefix = [] if is_root else ["sudo", "-n"]
    for credential_id in credential_ids:
        source = store_root / credential_id
        command = [
            *prefix,
            "/usr/bin/systemd-creds",
            "decrypt",
            f"--name={credential_id}",
            str(source),
            "/dev/null",
        ]
        try:
            proc = run_cmd(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
            ok = int(getattr(proc, "returncode", 1)) == 0
        except Exception:
            ok = False
        checks.append(
            {
                "check": "encrypted_credential_decrypt",
                "credential_id": credential_id,
                "ok": ok,
            }
        )
        if not ok:
            return {"ok": False, "checks": checks, "values_exposed": False}
    return {"ok": True, "checks": checks, "values_exposed": False}


def _atomic_write_text_preserve_metadata(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError(f"managed file must not be a symbolic link: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_stat = path.lstat() if path.exists() else None
    if existing_stat is not None and not stat.S_ISREG(existing_stat.st_mode):
        raise ValueError(f"managed file must be a regular file: {path}")
    payload = content.encode("utf-8")
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=path.parent)
    tmp_path = Path(raw_tmp)
    try:
        with os.fdopen(fd, "wb") as handle:
            if existing_stat is not None:
                os.fchmod(handle.fileno(), stat.S_IMODE(existing_stat.st_mode))
                if os.geteuid() == 0:
                    os.fchown(handle.fileno(), existing_stat.st_uid, existing_stat.st_gid)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _check_managed_path_no_symlinks(path: Path) -> str | None:
    target = Path(path).expanduser().absolute()
    for candidate in (target, *target.parents):
        if candidate.is_symlink():
            return str(candidate)
    return None


def _backup_service_profile(
    profile_path: Path, *, tag: str = "credential-migration"
) -> Path:
    if not profile_path.is_file() or profile_path.is_symlink():
        raise FileNotFoundError(f"service profile is unavailable: {profile_path}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup = profile_path.with_name(
        f"{profile_path.name}.pre-{tag}-{stamp}.bak"
    )
    shutil.copy2(profile_path, backup)
    return backup


def set_service_auto_upgrade(
    *,
    enabled: bool,
    repo_root: str | Path | None = None,
    runtime_root: str | Path | None = None,
    profile_path: str | Path | None = None,
    confirm: bool = False,
    systemd_unit_root: str | Path | None = None,
    managed_root_uid: int = 0,
    managed_root_gid: int = 0,
    run_cmd: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Preview or converge opt-in auto-upgrade in service.profile.json and host units.

    Dry-run is the default. Strictly scoped to systemd and the
    options-monitor-upgrade.{timer,service} unit pair; never modifies unrelated
    units, rejects unsafe symlinks or cross-instance runtime_root mismatches,
    writes service.profile.json atomically, and rolls back on failure.
    """
    desired_enabled = bool(enabled)
    requested_runtime = (
        Path(runtime_root).expanduser().absolute()
        if runtime_root is not None
        else None
    )
    target_profile_path = (
        Path(profile_path).expanduser().absolute()
        if profile_path is not None
        else ((requested_runtime or Path("/var/lib/options-monitor")) / "service.profile.json")
    )

    def _blocked(
        reason: str,
        *,
        status: str = "blocked",
        provider: str | None = None,
        resolved_repo: Path | None = None,
        resolved_runtime: Path | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        return {
            "checked": False,
            "supported": False,
            "ok": False,
            "status": status,
            "reason": reason,
            "confirmed": bool(confirm),
            "changed": False,
            "provider": provider,
            "auto_upgrade_enabled": desired_enabled,
            "profile_path": str(target_profile_path),
            "repo_root": str(resolved_repo) if resolved_repo is not None else (str(repo_root) if repo_root else None),
            "runtime_root": str(resolved_runtime or requested_runtime or target_profile_path.parent),
            **extra,
        }

    # Managed-path symlink safety before reading or backing up anything.
    for managed_candidate in (
        target_profile_path,
        *(tuple([requested_runtime]) if requested_runtime is not None else ()),
    ):
        unsafe = _check_managed_path_no_symlinks(managed_candidate)
        if unsafe is not None:
            return _blocked("service_path_unsafe", unsafe_path=unsafe)

    if not target_profile_path.exists():
        return _blocked("service_profile_missing")
    if not stat.S_ISREG(target_profile_path.lstat().st_mode):
        return _blocked("service_path_unsafe", unsafe_path=str(target_profile_path))

    original_profile = load_service_profile(target_profile_path)
    if has_group_query_deployment(original_profile):
        return _blocked(GROUP_QUERY_REVIEW, status=GROUP_QUERY_REVIEW)

    provider = str(
        original_profile.get("service_provider")
        or original_profile.get("provider")
        or ""
    ).strip().lower()
    if not provider:
        return _blocked("service_profile_missing")
    if provider != "systemd":
        return _blocked("auto_upgrade_toggle_requires_systemd", provider=provider)

    recorded_runtime_raw = str(original_profile.get("runtime_root") or "").strip()
    if not recorded_runtime_raw:
        return _blocked("service_instance_conflict", provider=provider)
    recorded_runtime = Path(recorded_runtime_raw).expanduser().absolute()
    unsafe_recorded_runtime = _check_managed_path_no_symlinks(recorded_runtime)
    if unsafe_recorded_runtime is not None:
        return _blocked(
            "service_path_unsafe",
            provider=provider,
            resolved_runtime=recorded_runtime,
            unsafe_path=unsafe_recorded_runtime,
        )
    if requested_runtime is not None and os.path.abspath(str(requested_runtime)) != os.path.abspath(str(recorded_runtime)):
        return _blocked(
            "service_instance_conflict",
            provider=provider,
            resolved_runtime=recorded_runtime,
            conflict_field="runtime_root",
        )
    if os.path.abspath(str(target_profile_path)) != os.path.abspath(str(recorded_runtime / "service.profile.json")):
        return _blocked(
            "service_instance_conflict",
            provider=provider,
            resolved_runtime=recorded_runtime,
            conflict_field="profile_path",
        )

    # Preserve legal repo release symlinks (e.g. current -> releases/vX.Y.Z);
    # compare normalized lexical paths just like service_lifecycle._same_scope.
    recorded_repo_raw = str(original_profile.get("repo_root") or "").strip()
    if repo_root is not None:
        resolved_repo = Path(os.path.abspath(str(Path(repo_root).expanduser())))
        if recorded_repo_raw and os.path.abspath(str(Path(recorded_repo_raw).expanduser())) != str(resolved_repo):
            return _blocked(
                "service_instance_conflict",
                provider=provider,
                resolved_repo=resolved_repo,
                resolved_runtime=recorded_runtime,
                conflict_field="repo_root",
            )
    else:
        resolved_repo = Path(os.path.abspath(str(Path(recorded_repo_raw or Path.cwd()).expanduser())))

    unit_root_raw = (
        systemd_unit_root
        or original_profile.get("systemd_unit_root")
        or os.environ.get("OM_SYSTEMD_UNIT_ROOT")
        or "/etc/systemd/system"
    )
    unit_root = Path(unit_root_raw).expanduser().absolute()
    for unit_candidate in (unit_root, *(unit_root / name for name in AUTO_UPGRADE_SYSTEMD_UNITS)):
        unsafe_unit = _check_managed_path_no_symlinks(unit_candidate)
        if unsafe_unit is not None:
            return _blocked(
                "service_path_unsafe",
                provider=provider,
                resolved_repo=resolved_repo,
                resolved_runtime=recorded_runtime,
                unsafe_path=unsafe_unit,
            )

    run_cmd_injected = run_cmd is not None
    live_systemctl = run_cmd_injected or unit_root == Path("/etc/systemd/system")
    effective_runner: Callable[..., Any] | None = (
        run_cmd if run_cmd_injected else (subprocess.run if live_systemctl else None)
    )

    raw_auto_upgrade = original_profile.get("auto_upgrade")
    original_services = _service_names_from_profile(original_profile)
    if isinstance(raw_auto_upgrade, dict) and "enabled" in raw_auto_upgrade:
        previous_enabled = bool(raw_auto_upgrade.get("enabled"))
    else:
        previous_enabled = AUTO_UPGRADE_SYSTEMD_TIMER in original_services

    render_input = copy.deepcopy(original_profile)
    render_input["auto_upgrade"] = (
        {"enabled": True, "schedule_beijing": "06:10"}
        if desired_enabled
        else {"enabled": False}
    )
    expected_bundle = _expected_bundle_from_profile(
        render_input,
        provider="systemd",
        repo_root=resolved_repo,
        runtime_root=recorded_runtime,
    )
    expected_profile = _bundle_profile(expected_bundle)
    expected_files = _expected_install_files(expected_bundle, provider="systemd")

    # Mutate ONLY auto_upgrade metadata and the two upgrade unit entries in profile.
    next_profile = copy.deepcopy(original_profile)
    original_non_upgrade = [
        item
        for item in (original_profile.get("services") or [])
        if str(item.get("name") if isinstance(item, dict) else item or "").strip()
        not in AUTO_UPGRADE_SYSTEMD_UNITS
    ]
    expected_non_upgrade = [
        item
        for item in (expected_profile.get("services") or [])
        if str(item.get("name") if isinstance(item, dict) else item or "").strip()
        not in AUTO_UPGRADE_SYSTEMD_UNITS
    ]
    if desired_enabled:
        next_profile["auto_upgrade"] = copy.deepcopy(expected_profile["auto_upgrade"])
        if original_non_upgrade == expected_non_upgrade:
            next_profile["services"] = copy.deepcopy(expected_profile["services"])
        else:
            next_profile["services"] = [
                *copy.deepcopy(original_non_upgrade),
                {"name": AUTO_UPGRADE_SYSTEMD_SERVICE},
                {"name": AUTO_UPGRADE_SYSTEMD_TIMER},
            ]
    else:
        next_profile.pop("auto_upgrade", None)
        next_profile["services"] = copy.deepcopy(original_non_upgrade)

    next_profile_content = json.dumps(next_profile, ensure_ascii=False, indent=2) + "\n"
    profile_changed = next_profile != original_profile

    ctx: dict[str, Any] = {
        "profile": original_profile,
        "provider": "systemd",
        "systemd_unit_root": unit_root,
        "managed_root_uid": int(managed_root_uid),
        "managed_root_gid": int(managed_root_gid),
        "run_cmd_injected": run_cmd_injected,
    }

    units_to_retire: list[str] = []
    units_to_write: list[str] = []
    missing_installed_units: list[str] = []
    mismatched_units: list[str] = []
    timer_needs_unmask = False
    timer_needs_enable = False
    timer_enabled_state: str | None = None
    timer_active_state: str | None = None

    def _probe_timer_states() -> tuple[str, str]:
        assert effective_runner is not None
        en_res = _run_systemctl(
            ctx, ["is-enabled", AUTO_UPGRADE_SYSTEMD_TIMER], run_cmd=effective_runner
        )
        act_res = _run_systemctl(
            ctx, ["is-active", AUTO_UPGRADE_SYSTEMD_TIMER], run_cmd=effective_runner
        )
        enabled_val = (
            str(en_res.get("stdout") or en_res.get("stderr") or "")
            .strip()
            .lower()
            .splitlines()
            or [""]
        )[0].strip()
        active_val = (
            str(act_res.get("stdout") or act_res.get("stderr") or "")
            .strip()
            .lower()
            .splitlines()
            or [""]
        )[0].strip()
        return enabled_val, active_val

    if desired_enabled:
        for name in (AUTO_UPGRADE_SYSTEMD_SERVICE, AUTO_UPGRADE_SYSTEMD_TIMER):
            unit_path = unit_root / name
            expected_content = str(expected_files[name].get("content") or "")
            if not unit_path.exists():
                units_to_write.append(name)
                missing_installed_units.append(name)
            elif not unit_path.is_file() or unit_path.read_text(encoding="utf-8") != expected_content:
                units_to_write.append(name)
                mismatched_units.append(name)
        if live_systemctl:
            if (unit_root / AUTO_UPGRADE_SYSTEMD_TIMER).is_file():
                timer_enabled_state, timer_active_state = _probe_timer_states()
                timer_needs_unmask = timer_enabled_state in {"masked", "masked-runtime"}
                timer_needs_enable = (
                    timer_enabled_state not in {"enabled", "enabled-runtime"}
                    or timer_active_state not in {"active", "reloading", "refreshing"}
                )
            else:
                timer_needs_enable = True
    else:
        for name in AUTO_UPGRADE_SYSTEMD_UNITS:
            if (unit_root / name).exists():
                units_to_retire.append(name)

    target_drift = {
        "scope": list(AUTO_UPGRADE_SYSTEMD_UNITS),
        "profile_content_changed": profile_changed,
        "extra_profile_units": sorted(
            name for name in AUTO_UPGRADE_SYSTEMD_UNITS
            if not desired_enabled and name in original_services
        ),
        "extra_managed_units": sorted(units_to_retire),
        "missing_profile_units": sorted(
            name for name in AUTO_UPGRADE_SYSTEMD_UNITS
            if desired_enabled and name not in original_services
        ),
        "missing_installed_units": sorted(missing_installed_units),
        "mismatched_units": sorted(mismatched_units),
        **(
            {
                "timer_activation_state": timer_enabled_state,
                "timer_active_state": timer_active_state,
            }
            if desired_enabled and live_systemctl
            else {}
        ),
    }
    already_converged = bool(
        previous_enabled is desired_enabled
        and not profile_changed
        and not units_to_retire
        and not units_to_write
        and not timer_needs_unmask
        and not timer_needs_enable
    )
    base: dict[str, Any] = {
        "checked": True,
        "supported": True,
        "ok": True,
        "status": "already_converged" if already_converged else "dry_run",
        "reason": None,
        "confirmed": bool(confirm),
        "changed": False,
        "provider": "systemd",
        "auto_upgrade_enabled": desired_enabled,
        "previous_auto_upgrade_enabled": previous_enabled,
        "profile_path": str(target_profile_path),
        "repo_root": str(resolved_repo),
        "runtime_root": str(recorded_runtime),
        "target_drift": target_drift,
    }
    if already_converged or not confirm:
        return base

    try:
        backup_path = _backup_service_profile(
            target_profile_path,
            tag="auto-upgrade",
        )
    except Exception as exc:
        return {
            **base,
            "ok": False,
            "status": "blocked",
            "reason": "service_profile_backup_failed",
            "error": f"{type(exc).__name__}: {exc}",
        }

    operations: list[dict[str, Any]] = []
    errors: list[str] = []
    profile_written = False
    written_units: list[str] = []
    retired_units: list[str] = []
    prior_unit_contents: dict[str, str | None] = {}
    prior_timer_enabled = timer_enabled_state
    prior_timer_active = timer_active_state

    def _rollback(
        *,
        restore_profile: bool,
        restore_units: list[str] | None = None,
        remove_new_units: list[str] | None = None,
        restore_timer_state: bool = False,
    ) -> dict[str, Any]:
        rb_errors: list[str] = []
        if restore_profile:
            try:
                _atomic_write_text_preserve_metadata(
                    target_profile_path,
                    backup_path.read_text(encoding="utf-8"),
                )
            except Exception as exc:
                rb_errors.append(f"restore profile: {type(exc).__name__}: {exc}")
        for unit_name in restore_units or []:
            saved = prior_unit_contents.get(unit_name)
            if saved is not None:
                res = _write_text_with_sudo_fallback(
                    unit_root / unit_name,
                    saved,
                    ctx=ctx,
                    run_cmd=effective_runner,
                    allow_sudo_fallback=live_systemctl,
                )
                if not res.get("ok"):
                    rb_errors.append(f"restore {unit_name}: {res.get('error') or res.get('stderr') or res.get('returncode')}")
        for unit_name in remove_new_units or []:
            if prior_unit_contents.get(unit_name) is None:
                res = _delete_unit_with_sudo_fallback(
                    unit_root / unit_name,
                    run_cmd=effective_runner,
                    allow_sudo_fallback=live_systemctl,
                )
                if not res.get("ok"):
                    rb_errors.append(f"remove {unit_name}: {res.get('error') or res.get('stderr') or res.get('returncode')}")
        if (restore_units or remove_new_units or restore_timer_state) and live_systemctl:
            assert effective_runner is not None
            reload_rb = _run_systemctl(ctx, ["daemon-reload"], run_cmd=effective_runner)
            if not reload_rb.get("ok"):
                rb_errors.append(f"rollback daemon-reload: {reload_rb.get('stderr') or reload_rb.get('returncode')}")
        if restore_timer_state and live_systemctl and not rb_errors:
            assert effective_runner is not None
            was_enabled = prior_timer_enabled in {"enabled", "enabled-runtime"}
            was_active = prior_timer_active in {"active", "reloading", "refreshing"}
            was_masked = prior_timer_enabled in {"masked", "masked-runtime"}
            restore_cmds: list[list[str]] = []
            if was_enabled and was_active:
                restore_cmds.append(["enable", "--now", AUTO_UPGRADE_SYSTEMD_TIMER])
            elif was_enabled:
                restore_cmds.append(["enable", AUTO_UPGRADE_SYSTEMD_TIMER])
            elif was_active:
                restore_cmds.append(["start", AUTO_UPGRADE_SYSTEMD_TIMER])
            elif was_masked:
                restore_cmds.append(["mask", AUTO_UPGRADE_SYSTEMD_TIMER])
            elif prior_timer_enabled in {"disabled", "static"} or prior_timer_active == "inactive":
                restore_cmds.append(["disable", "--now", AUTO_UPGRADE_SYSTEMD_TIMER])
            else:
                rb_errors.append(
                    f"restore {AUTO_UPGRADE_SYSTEMD_TIMER} state unknown: "
                    f"enabled={prior_timer_enabled!r} active={prior_timer_active!r}"
                )
            for cmd in restore_cmds:
                res = _run_systemctl(ctx, cmd, run_cmd=effective_runner)
                operations.append({**res, "rollback": True})
                if not res.get("ok"):
                    rb_errors.append(
                        f"rollback {' '.join(cmd)}: "
                        f"{res.get('stderr') or res.get('stdout') or res.get('error') or res.get('returncode')}"
                    )
            if not rb_errors:
                verified_enabled, verified_active = _probe_timer_states()
                if was_enabled and verified_enabled not in {"enabled", "enabled-runtime"}:
                    rb_errors.append(
                        f"verify {AUTO_UPGRADE_SYSTEMD_TIMER} enabled: expected {prior_timer_enabled}, got {verified_enabled or 'unknown'}"
                    )
                if was_active and verified_active not in {"active", "reloading", "refreshing"}:
                    rb_errors.append(
                        f"verify {AUTO_UPGRADE_SYSTEMD_TIMER} active: expected {prior_timer_active}, got {verified_active or 'unknown'}"
                    )
                if was_masked and verified_enabled not in {"masked", "masked-runtime"}:
                    rb_errors.append(
                        f"verify {AUTO_UPGRADE_SYSTEMD_TIMER} masked: expected {prior_timer_enabled}, got {verified_enabled or 'unknown'}"
                    )
                if (
                    not was_enabled
                    and not was_masked
                    and prior_timer_enabled in {"disabled", "static"}
                    and verified_enabled in {"enabled", "enabled-runtime"}
                ):
                    rb_errors.append(
                        f"verify {AUTO_UPGRADE_SYSTEMD_TIMER} disabled: expected {prior_timer_enabled}, got {verified_enabled}"
                    )
                if (
                    not was_active
                    and prior_timer_active == "inactive"
                    and verified_active in {"active", "reloading", "refreshing"}
                ):
                    rb_errors.append(
                        f"verify {AUTO_UPGRADE_SYSTEMD_TIMER} inactive: expected inactive, got {verified_active}"
                    )
        return {"attempted": True, "ok": not rb_errors, "errors": rb_errors}

    if profile_changed:
        try:
            _atomic_write_text_preserve_metadata(target_profile_path, next_profile_content)
        except Exception as exc:
            errors.append(f"write {target_profile_path}: {type(exc).__name__}: {exc}")
            return {
                **base,
                "ok": False,
                "status": "apply_failed",
                "reason": "service_profile_write_failed",
                "changed": False,
                "backup_path": str(backup_path),
                "operations": operations,
                "apply_errors": errors,
            }
        profile_written = True
        operations.append({"operation": "write_profile", "path": str(target_profile_path), "ok": True})

    if not desired_enabled:
        if (
            live_systemctl
            and (unit_root / AUTO_UPGRADE_SYSTEMD_TIMER).is_file()
        ):
            prior_timer_enabled, prior_timer_active = _probe_timer_states()
        timer_disabled = False
        for name in units_to_retire:
            unit_path = unit_root / name
            if unit_path.is_file():
                try:
                    prior_unit_contents[name] = unit_path.read_text(encoding="utf-8")
                except OSError:
                    prior_unit_contents[name] = None
            if live_systemctl:
                assert effective_runner is not None
                stop_result = _run_systemctl(ctx, ["disable", "--now", name], run_cmd=effective_runner)
                operations.append(stop_result)
                if not stop_result.get("ok"):
                    errors.append(
                        f"retire {name}: "
                        f"{stop_result.get('stderr') or stop_result.get('stdout') or stop_result.get('error') or stop_result.get('returncode')}"
                    )
                    rollback = _rollback(
                        restore_profile=profile_written,
                        restore_units=list(retired_units),
                        restore_timer_state=timer_disabled,
                    )
                    return {
                        **base,
                        "ok": False,
                        "status": "rolled_back" if rollback["ok"] else "rollback_failed",
                        "reason": "auto_upgrade_retire_failed",
                        "changed": False if rollback["ok"] else bool(profile_written or retired_units or timer_disabled),
                        "backup_path": str(backup_path),
                        "operations": operations,
                        "apply_errors": errors,
                        "retired_units": sorted(retired_units),
                        "rollback": rollback,
                    }
                if name == AUTO_UPGRADE_SYSTEMD_TIMER:
                    timer_disabled = True
            delete_result = _delete_unit_with_sudo_fallback(
                unit_path,
                run_cmd=effective_runner,
                allow_sudo_fallback=live_systemctl,
            )
            operations.append({**delete_result, "unit": name})
            if not delete_result.get("ok"):
                errors.append(
                    f"delete {unit_path}: "
                    f"{delete_result.get('error') or delete_result.get('stderr') or delete_result.get('returncode')}"
                )
                rollback = _rollback(
                    restore_profile=profile_written,
                    restore_units=list(retired_units),
                    restore_timer_state=timer_disabled,
                )
                return {
                    **base,
                    "ok": False,
                    "status": "rolled_back" if rollback["ok"] else "rollback_failed",
                    "reason": "auto_upgrade_retire_failed",
                    "changed": False if rollback["ok"] else bool(profile_written or retired_units or timer_disabled),
                    "backup_path": str(backup_path),
                    "operations": operations,
                    "apply_errors": errors,
                    "retired_units": sorted(retired_units),
                    "rollback": rollback,
                }
            retired_units.append(name)
        if retired_units and live_systemctl:
            assert effective_runner is not None
            reload_result = _run_systemctl(ctx, ["daemon-reload"], run_cmd=effective_runner)
            operations.append(reload_result)
            if not reload_result.get("ok"):
                errors.append(
                    f"daemon-reload after retire: "
                    f"{reload_result.get('stderr') or reload_result.get('stdout') or reload_result.get('returncode')}"
                )
    else:
        for name in units_to_write:
            unit_path = unit_root / name
            prior_unit_contents[name] = (
                unit_path.read_text(encoding="utf-8") if unit_path.is_file() else None
            )
            write_result = _write_text_with_sudo_fallback(
                unit_path,
                str(expected_files[name].get("content") or ""),
                ctx=ctx,
                run_cmd=effective_runner,
                allow_sudo_fallback=live_systemctl,
            )
            operations.append({**write_result, "unit": name})
            if not write_result.get("ok"):
                errors.append(
                    f"write {unit_path}: "
                    f"{write_result.get('error') or write_result.get('stderr') or write_result.get('returncode')}"
                )
                rollback = _rollback(
                    restore_profile=profile_written,
                    restore_units=[u for u in written_units if prior_unit_contents.get(u) is not None],
                    remove_new_units=[u for u in written_units if prior_unit_contents.get(u) is None],
                )
                return {
                    **base,
                    "ok": False,
                    "status": "rolled_back" if rollback["ok"] else "rollback_failed",
                    "reason": "auto_upgrade_unit_write_failed",
                    "changed": False if rollback["ok"] else bool(profile_written or written_units),
                    "backup_path": str(backup_path),
                    "operations": operations,
                    "apply_errors": errors,
                    "written_units": sorted(written_units),
                    "rollback": rollback,
                }
            written_units.append(name)
        if live_systemctl:
            assert effective_runner is not None
            systemctl_steps: list[list[str]] = []
            if written_units:
                systemctl_steps.append(["daemon-reload"])
            if timer_needs_unmask:
                systemctl_steps.append(["unmask", AUTO_UPGRADE_SYSTEMD_TIMER])
            if timer_needs_enable:
                systemctl_steps.append(["enable", "--now", AUTO_UPGRADE_SYSTEMD_TIMER])
            elif AUTO_UPGRADE_SYSTEMD_TIMER in written_units:
                systemctl_steps.append(["restart", AUTO_UPGRADE_SYSTEMD_TIMER])
            timer_mutated = False
            for step in systemctl_steps:
                res = _run_systemctl(ctx, step, run_cmd=effective_runner)
                operations.append(res)
                if not res.get("ok"):
                    errors.append(
                        f"{' '.join(step)}: "
                        f"{res.get('stderr') or res.get('stdout') or res.get('error') or res.get('returncode')}"
                    )
                    rollback = _rollback(
                        restore_profile=profile_written,
                        restore_units=[u for u in written_units if prior_unit_contents.get(u) is not None],
                        remove_new_units=[u for u in written_units if prior_unit_contents.get(u) is None],
                        restore_timer_state=timer_mutated and prior_timer_enabled is not None,
                    )
                    return {
                        **base,
                        "ok": False,
                        "status": "rolled_back" if rollback["ok"] else "rollback_failed",
                        "reason": "auto_upgrade_activation_failed",
                        "changed": False if rollback["ok"] else bool(profile_written or written_units or timer_mutated),
                        "backup_path": str(backup_path),
                        "operations": operations,
                        "apply_errors": errors,
                        "written_units": sorted(written_units),
                        "rollback": rollback,
                    }
                if step[0] in {"unmask", "enable", "restart"}:
                    timer_mutated = True

    failed = bool(errors)
    return {
        **base,
        "ok": not failed,
        "status": (
            "apply_failed"
            if failed
            else ("enabled" if desired_enabled else "disabled")
        ),
        "reason": "auto_upgrade_reconcile_failed" if failed else None,
        "changed": bool(profile_written or written_units or retired_units or (live_systemctl and (timer_needs_unmask or timer_needs_enable))),
        "backup_path": str(backup_path),
        "operations": operations,
        "apply_errors": errors,
        "written_units": sorted(written_units),
        "retired_units": sorted(retired_units),
    }


def _service_drift_apply_failed(result: dict[str, Any]) -> bool:
    return bool(
        result.get("apply_errors")
        or result.get("summary", {}).get("ok") is not True
    )


def _restart_and_verify_credential_consumers(
    ctx: dict[str, Any],
    *,
    profile: dict[str, Any],
    service_names: list[str],
    run_cmd: Callable[..., Any],
) -> dict[str, Any]:
    restart_ctx = {**ctx, "profile": profile}
    restarted: list[str] = []
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    for name in service_names:
        restart_result = _run_systemctl(restart_ctx, ["restart", name], run_cmd=run_cmd)
        checks.append({"service": name, "action": "restart", "ok": bool(restart_result.get("ok"))})
        if not restart_result.get("ok"):
            errors.append(name)
            break
        active_result = _run_systemctl(restart_ctx, ["is-active", name], run_cmd=run_cmd)
        active_state = str(active_result.get("stdout") or "").strip().lower().splitlines()
        active_ok = bool(active_result.get("ok") and active_state and active_state[0] == "active")
        checks.append({"service": name, "action": "is-active", "ok": active_ok})
        if not active_ok:
            errors.append(name)
            break
        restarted.append(name)
    return {"ok": not errors, "restarted": restarted, "checks": checks, "errors": errors}


def _rollback_secret_credential_migration(
    ctx: dict[str, Any],
    *,
    original_profile: dict[str, Any],
    target_profile: dict[str, Any],
    target_helper_existed: bool,
    active_services: list[str],
    managed_root_uid: int,
    managed_root_gid: int,
    run_cmd: Callable[..., Any],
) -> dict[str, Any]:
    reconcile = service_drift(
        repo_root=ctx["repo_root"],
        runtime_root=ctx["runtime_root"],
        profile_path=ctx["profile_path"],
        profile=original_profile,
        confirm=True,
        systemd_unit_root=ctx["systemd_unit_root"],
        managed_root_uid=managed_root_uid,
        managed_root_gid=managed_root_gid,
        run_cmd=run_cmd,
    )
    restart = _restart_and_verify_credential_consumers(
        ctx,
        profile=original_profile,
        service_names=active_services,
        run_cmd=run_cmd,
    )
    target_cleanup = _cleanup_rolled_back_runtime_credentials(
        profile=target_profile,
        helper_existed_before=target_helper_existed,
        run_cmd=run_cmd,
    )
    ok = bool(
        not _service_drift_apply_failed(reconcile)
        and restart.get("ok")
        and target_cleanup.get("ok")
    )
    return {
        "ok": ok,
        "service_reconcile": reconcile,
        "restart": restart,
        "target_cleanup": target_cleanup,
    }


def _runtime_credential_helper_path(profile: dict[str, Any]) -> Path | None:
    secret_raw = profile.get("secret_credentials")
    secret = secret_raw if isinstance(secret_raw, dict) else {}
    if str(secret.get("delivery") or "").strip().lower() != "runtime-files":
        return None
    raw_path = str(secret.get("helper_path") or DEFAULT_SECRET_CREDENTIAL_HELPER)
    path = Path(raw_path).expanduser()
    if (
        not path.is_absolute()
        or ".." in path.parts
        or path.name != DEFAULT_SECRET_CREDENTIAL_HELPER.name
    ):
        raise ValueError("unsafe runtime credential helper path in service profile")
    return path


def _cleanup_rolled_back_runtime_credentials(
    *,
    profile: dict[str, Any],
    helper_existed_before: bool,
    run_cmd: Callable[..., Any],
) -> dict[str, Any]:
    helper_path = _runtime_credential_helper_path(profile)
    if helper_path is None:
        return {"ok": True, "status": "not_applicable", "cleaned_units": []}
    if not helper_path.exists() or helper_path.is_symlink():
        return {
            "ok": not helper_path.is_symlink(),
            "status": "helper_missing" if not helper_path.is_symlink() else "unsafe_helper",
            "cleaned_units": [],
        }
    secret_raw = profile.get("secret_credentials")
    secret = secret_raw if isinstance(secret_raw, dict) else {}
    bindings_raw = secret.get("service_credentials")
    bindings = bindings_raw if isinstance(bindings_raw, dict) else {}
    try:
        is_root = os.geteuid() == 0
    except (AttributeError, OSError):
        is_root = False
    prefix = [] if is_root else ["sudo", "-n"]
    cleaned_units: list[str] = []
    errors: list[str] = []
    for service_name, raw_logical_names in sorted(bindings.items()):
        logical_names = raw_logical_names if isinstance(raw_logical_names, list) else []
        credential_ids: list[str] = []
        for logical_name in logical_names:
            spec = credential_spec(str(logical_name or ""))
            if spec is None:
                errors.append(str(service_name))
                break
            credential_ids.append(spec.systemd_credential_id)
        if not credential_ids or str(service_name) in errors:
            continue
        command = [
            *prefix,
            str(helper_path),
            "cleanup",
            "--unit",
            str(service_name),
        ]
        for credential_id in credential_ids:
            command.extend(["--credential-id", credential_id])
        try:
            proc = run_cmd(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
            ok = int(getattr(proc, "returncode", 1)) == 0
        except Exception:
            ok = False
        if ok:
            cleaned_units.append(str(service_name))
        else:
            errors.append(str(service_name))
    helper_retired = False
    if not errors and not helper_existed_before:
        delete_result = _delete_unit_with_sudo_fallback(helper_path, run_cmd=run_cmd)
        helper_retired = bool(delete_result.get("ok"))
        if not helper_retired:
            errors.append(str(helper_path))
    return {
        "ok": not errors,
        "status": "cleaned" if not errors else "cleanup_failed",
        "cleaned_units": cleaned_units,
        "helper_retired": helper_retired,
        "errors": errors,
    }


def _legacy_secret_runtime_paths(profile: dict[str, Any]) -> list[Path]:
    credential_raw = profile.get("feishu_agent_credential")
    credential = credential_raw if isinstance(credential_raw, dict) else {}
    candidates = (
        (
            credential.get("helper_path") or DEFAULT_FEISHU_AGENT_CREDENTIAL_HELPER,
            DEFAULT_FEISHU_AGENT_CREDENTIAL_HELPER.name,
        ),
        (
            credential.get("runtime_env_file") or DEFAULT_FEISHU_AGENT_CREDENTIAL_ENV_FILE,
            DEFAULT_FEISHU_AGENT_CREDENTIAL_ENV_FILE.name,
        ),
    )
    paths: list[Path] = []
    for raw_path, required_name in candidates:
        path = Path(str(raw_path)).expanduser()
        if not path.is_absolute() or ".." in path.parts or path.name != required_name:
            raise ValueError(f"unsafe legacy credential migration path: {required_name}")
        paths.append(path)
    return paths


def _legacy_secret_delivery_detected(
    profile: dict[str, Any],
    *,
    original_drift: dict[str, Any],
    legacy_paths: list[Path],
) -> bool:
    credential_raw = profile.get("feishu_agent_credential")
    credential = credential_raw if isinstance(credential_raw, dict) else {}
    if credential.get("enabled") or FEISHU_AGENT_CREDENTIAL_SERVICE in _service_names_from_profile(profile):
        return True
    if any(path.exists() or path.is_symlink() for path in legacy_paths):
        return True
    return any(
        Path(str(path)).name
        in {FEISHU_AGENT_CREDENTIAL_DROPIN, SECRET_BACKEND_COMPAT_DROPIN}
        for path in original_drift.get("installed_managed_files") or []
    )


def _retire_legacy_secret_runtime_paths(
    ctx: dict[str, Any],
    *,
    paths: list[Path],
    run_cmd: Callable[..., Any],
) -> dict[str, Any]:
    retired: list[str] = []
    operations: list[dict[str, Any]] = []
    errors: list[str] = []
    for path in paths:
        result = _delete_unit_with_sudo_fallback(path, run_cmd=run_cmd)
        operations.append(result)
        if result.get("ok"):
            retired.append(str(path))
        else:
            errors.append(str(path))
    return {"ok": not errors, "retired": retired, "errors": errors, "operations": operations}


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


def _effective_profile_with_legacy_feishu_credential(
    profile: dict[str, Any],
    *,
    ctx: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if str(ctx.get("provider") or "").strip().lower() != "systemd":
        return profile, []
    if "feishu_agent_credential" in profile:
        return profile, []

    profile_services = set(_service_names_from_profile(profile))
    inferred_from_profile = FEISHU_AGENT_CREDENTIAL_SERVICE in profile_services
    unit_path = LEGACY_FEISHU_AGENT_CREDENTIAL_UNIT_PATH
    dropin_root = Path(ctx["systemd_unit_root"])
    legacy_dropins = sorted(
        path
        for path in dropin_root.glob(
            f"options-monitor-*.service.d/{FEISHU_AGENT_CREDENTIAL_DROPIN}"
        )
        if path.is_file() and not is_group_query_unit(path.parent.name)
    ) if dropin_root.exists() else []
    inferred_from_legacy = unit_path.is_file() and bool(legacy_dropins)
    if not inferred_from_profile and not inferred_from_legacy:
        return profile, []

    effective = dict(profile)
    effective["feishu_agent_credential"] = {
        "enabled": True,
        "service_name": FEISHU_AGENT_CREDENTIAL_SERVICE,
        "helper_path": str(DEFAULT_FEISHU_AGENT_CREDENTIAL_HELPER),
        "agent_store": str(DEFAULT_FEISHU_AGENT_CREDENTIAL_STORE),
        "holdings_store": str(DEFAULT_FEISHU_HOLDINGS_CREDENTIAL_STORE),
        "runtime_env_file": str(DEFAULT_FEISHU_AGENT_CREDENTIAL_ENV_FILE),
    }
    return effective, [
        {
            "code": "legacy_feishu_agent_credential_inferred",
            "source": "profile_service" if inferred_from_profile else "installed_assets",
            "unit_path": str(unit_path),
            "dropin_count": len(legacy_dropins),
        }
    ]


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
    effective_profile, profile_compatibility_warnings = _effective_profile_with_legacy_feishu_credential(
        profile,
        ctx=ctx,
    )
    ctx["effective_profile"] = effective_profile
    bundle = _expected_bundle_from_profile(
        effective_profile,
        provider=provider,
        repo_root=ctx["repo_root"],
        runtime_root=ctx["runtime_root"],
    )
    compatibility_warnings_raw = bundle.get("compatibility_warnings")
    compatibility_warnings = list(profile_compatibility_warnings)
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
            if name in installed and (name.endswith(".timer") or name == FEISHU_AGENT_CREDENTIAL_SERVICE)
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
    execution_states = _execution_states(
        provider=provider,
        expected_files=expected_files,
        installed_units=installed_units,
        ctx=ctx,
    )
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
        for dropin_name in (
            FEISHU_AGENT_CREDENTIAL_DROPIN,
            SECRET_CREDENTIAL_DROPIN,
            SECRET_BACKEND_COMPAT_DROPIN,
        ):
            for path in root.glob(f"options-monitor-*.service.d/{dropin_name}"):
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
        if (
            not name.endswith(".timer")
            and name != FEISHU_AGENT_CREDENTIAL_SERVICE
        ) or name not in installed:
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


def _execution_states(
    *,
    provider: str,
    expected_files: dict[str, dict[str, Any]],
    installed_units: list[str],
    ctx: dict[str, Any],
) -> dict[str, str]:
    if provider != "systemd" or not _live_systemctl_enabled(ctx):
        return {}
    installed = set(installed_units)
    if (
        FEISHU_AGENT_CREDENTIAL_SERVICE not in expected_files
        or FEISHU_AGENT_CREDENTIAL_SERVICE not in installed
    ):
        return {}
    properties = ctx.get("systemd_properties", {})
    if FEISHU_AGENT_CREDENTIAL_SERVICE in properties:
        result_name = properties[FEISHU_AGENT_CREDENTIAL_SERVICE].get("Result")
        return {FEISHU_AGENT_CREDENTIAL_SERVICE: str(result_name).strip().lower() if result_name else "query_failed"}
    result = _run_systemctl(
        ctx,
        [
            "show",
            "--property=Result",
            "--value",
            FEISHU_AGENT_CREDENTIAL_SERVICE,
        ],
        run_cmd=ctx.get("run_cmd") or subprocess.run,
    )
    if not result.get("ok"):
        return {FEISHU_AGENT_CREDENTIAL_SERVICE: "query_failed"}
    state = str(result.get("stdout") or "").strip().lower().splitlines()
    value = state[0].strip() if state else ""
    return {FEISHU_AGENT_CREDENTIAL_SERVICE: value or "unknown"}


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
        "feishu_agent_credential",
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
            _atomic_write_text_preserve_metadata(
                ctx["profile_path"],
                _expected_profile_content(bundle),
            )
        except Exception as exc:
            errors.append(f"write {ctx['profile_path']}: {type(exc).__name__}: {exc}")
            return {
                "changed": bool(
                    written_units or written_managed_files or retired_managed_files
                ),
                "errors": errors,
                "written_units": written_units,
                "written_managed_files": written_managed_files,
                "retired_managed_files": retired_managed_files,
                "enabled_timers": [],
                "enabled_services": [],
                "started_services": [],
                "restarted_timers": [],
                "preserved_activation_units": sorted(
                    before.get("preserved_activation_units") or []
                ),
                "deferred_restart_units": [],
                "retired_units": [],
                "profile_written": False,
            }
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
    execution_drift = set(before.get("execution_drift_units") or [])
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
        and (
            item.endswith(".timer")
            or item == FEISHU_AGENT_CREDENTIAL_SERVICE
        )
    ):
        result = _run_systemctl(ctx, ["enable", "--now", name], run_cmd=run_cmd)
        operations.append(result)
        if result.get("ok"):
            if name.endswith(".timer"):
                enabled_timers.append(name)
            else:
                enabled_services.append(name)
        else:
            errors.append(f"enable {name}: {result.get('stderr') or result.get('stdout') or result.get('returncode')}")
    credential_refresh_needed = bool(
        FEISHU_AGENT_CREDENTIAL_SERVICE in mismatched
        or FEISHU_AGENT_CREDENTIAL_SERVICE in execution_drift
        or any(
            expected_managed_files.get(key, {}).get("kind") == "systemd_executable"
            for key in written_managed_files
        )
    )
    if (
        live_systemctl
        and credential_refresh_needed
        and FEISHU_AGENT_CREDENTIAL_SERVICE not in missing
        and FEISHU_AGENT_CREDENTIAL_SERVICE not in activation_drift
    ):
        result = _run_systemctl(
            ctx,
            ["start", FEISHU_AGENT_CREDENTIAL_SERVICE],
            run_cmd=run_cmd,
        )
        operations.append(result)
        if result.get("ok"):
            started_services.append(FEISHU_AGENT_CREDENTIAL_SERVICE)
        else:
            errors.append(
                f"start {FEISHU_AGENT_CREDENTIAL_SERVICE}: "
                f"{result.get('stderr') or result.get('stdout') or result.get('returncode')}"
            )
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
    failed_retired_timers: set[str] = set()
    for name in sorted(
        before.get("extra_managed_units", []),
        key=lambda unit: (not unit.endswith(".timer"), unit),
    ):
        if name.endswith(".service") and name.removesuffix(".service") in failed_retired_timers:
            errors.append(
                f"retire {name}: skipped because paired timer failed to retire"
            )
            continue
        if live_systemctl:
            stop_result = _run_systemctl(ctx, ["disable", "--now", name], run_cmd=run_cmd)
            operations.append(stop_result)
            if not stop_result.get("ok"):
                errors.append(
                    f"retire {name}: "
                    f"{stop_result.get('stderr') or stop_result.get('stdout') or stop_result.get('returncode')}"
                )
                if name.endswith(".timer"):
                    failed_retired_timers.add(name.removesuffix(".timer"))
                continue
        path = Path(ctx["systemd_unit_root"]) / name
        delete_result = _delete_unit_with_sudo_fallback(path, run_cmd=run_cmd)
        operations.append({**delete_result, "unit": name})
        if not delete_result.get("ok"):
            errors.append(f"delete {path}: {delete_result.get('error') or delete_result.get('stderr') or delete_result.get('returncode')}")
            if name.endswith(".timer"):
                failed_retired_timers.add(name.removesuffix(".timer"))
            continue
        retired_units.append(name)
        retired_paths_changed = True
    retired_units.sort()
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


def _delete_unit_with_sudo_fallback(
    path: Path,
    *,
    run_cmd: Callable[..., Any] | None,
    allow_sudo_fallback: bool = True,
) -> dict[str, Any]:
    try:
        path.unlink()
        return {"operation": "delete_unit", "path": str(path), "ok": True, "sudo_fallback": False}
    except FileNotFoundError:
        return {"operation": "delete_unit", "path": str(path), "ok": True, "sudo_fallback": False, "already_missing": True}
    except Exception as exc:
        first_error = f"{type(exc).__name__}: {exc}"
    if not allow_sudo_fallback or run_cmd is None:
        return {
            "operation": "delete_unit",
            "path": str(path),
            "ok": False,
            "error": first_error,
            "sudo_fallback": False,
        }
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
    run_cmd: Callable[..., Any] | None,
    mode: int | None = None,
    owner_uid: int | None = None,
    owner_gid: int | None = None,
    allow_sudo_fallback: bool = True,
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

    if str(ctx.get("provider") or "") != "systemd" or not allow_sudo_fallback or run_cmd is None:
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
    "migrate_service_credentials",
    "service_drift",
    "service_drift_status",
    "set_service_auto_upgrade",
]
